import { useEffect, useMemo, useRef, useState } from 'react';
import { CheckSquare, Download, Search, Square, X } from 'lucide-react';
import { Button } from './ui/button';
import { Input } from './ui/input';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from './ui/select';
import { Tabs, TabsContent, TabsList, TabsTrigger } from './ui/tabs';

type PriceFormat = {
  id: string | number;
  name: string;
  code: string;
  branch: string;
  sapCategory?: string;
};

type ReportType = 'rank-1' | 'decreases';

type ReportPriceList = {
  id: number | string;
  number: string;
  format: string;
  formatName?: string;
  branch: string;
  date: string;
  createdAt: string;
  activationDate: string;
  skuCount: number;
};

type ReportContextOption = {
  priceFormat: PriceFormat;
  priceLists: ReportPriceList[];
  availableActivationDates?: string[];
  latestPriceListsByActivationDate?: ReportPriceList[];
  latestPriceList?: ReportPriceList | null;
};

type AppliedContext = {
  priceFormatId: number | string;
};

type ReportPayload = {
  items: any[];
  total: number;
  page: number;
  limit: number;
  context?: {
    branch: string;
    activationDate?: string;
    currentActivationDate?: string;
    previousActivationDate?: string;
    comparisonMode?: 'auto' | 'manual';
    selectedFormatCount: number;
    contexts: Array<{
      priceFormatId: number | string;
      priceFormatCode: string;
      priceFormatName: string;
      priceListNumber: string;
      customerCategory: string;
      calculatedAtDisplay: string;
      totalCalculated: number;
      currentPriceListId?: number | string | null;
      currentPriceListNumber?: string;
      previousPriceListNumber?: string;
      requestedCurrentActivationDate?: string;
      requestedPreviousActivationDate?: string;
      comparisonMode?: 'auto' | 'manual';
      currentActivationDate?: string;
      currentCreatedAt?: string;
      previousActivationDate?: string;
      previousCreatedAt?: string;
      currentAvailable?: boolean;
      previousAvailable?: boolean;
      comparisonAvailable?: boolean;
      warnings?: string[];
    }>;
  };
  summary?: Record<string, number>;
};

type ReportsTabProps = {
  branch: string;
  selectedFormatCode: string;
  priceFormats: PriceFormat[];
};

const parseJsonOrNull = (text: string) => {
  try {
    return text ? JSON.parse(text) : null;
  } catch {
    return null;
  }
};

const fmtNumber = (value: unknown, maximumFractionDigits = 2) => {
  if (value === null || value === undefined || value === '') return '—';
  const n = Number(value);
  if (!Number.isFinite(n)) return '—';
  return n.toLocaleString('ru-RU', { maximumFractionDigits });
};

const fmtPercent = (value: unknown) => {
  if (value === null || value === undefined || value === '') return '—';
  const n = Number(value);
  if (!Number.isFinite(n)) return '—';
  return `${(n * 100).toLocaleString('ru-RU', { minimumFractionDigits: 1, maximumFractionDigits: 1 })}%`;
};

const endpointFor = (reportType: ReportType) => (reportType === 'rank-1' ? 'rank-1' : 'decreases');

const requestBody = (branchFilter: string, currentActivationDate: string, previousActivationDate: string, contexts: AppliedContext[], q: string, page: number, limit: number) => ({
  branch: branchFilter,
  currentActivationDate,
  ...(previousActivationDate ? { previousActivationDate } : {}),
  contexts,
  q: q.trim(),
  page,
  limit,
});

type PreviewRequest = {
  url: string;
  body: string;
};

type PreviewResult = {
  request: PreviewRequest;
  payload: ReportPayload | null;
  error: string;
};

const contextId = (item: ReportContextOption) => String(item.priceFormat.id);

const activationDatesFor = (item: ReportContextOption) =>
  (item.availableActivationDates || item.priceLists.map((list) => list.activationDate)).filter(Boolean);

const manualDatesKey = 'reports.manualDates';

type SavedReportDates = {
  branch: string;
  current: string;
  previous: string;
  formatIds: string[];
};

const readSavedReportDates = (branch: string): SavedReportDates | null => {
  try {
    const saved = JSON.parse(sessionStorage.getItem(manualDatesKey) || 'null');
    const isDate = (value: unknown) => typeof value === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(value);
    if (saved?.branch === branch && isDate(saved.current) &&
      (saved.previous === '' || (isDate(saved.previous) && saved.previous < saved.current)) &&
      Array.isArray(saved.formatIds) && saved.formatIds.every((id: unknown) => typeof id === 'string')) {
      return saved;
    }
  } catch {
    // Reports still work when session storage is unavailable.
  }
  return null;
};

const formatActivationDate = (value: string) => {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
  return match ? `${match[3]}.${match[2]}.${match[1]}` : value;
};

const contextBaseLabel = (item: ReportContextOption) => {
  const category = String(item.priceFormat.sapCategory || '').trim();
  if (category) return /^кат(?:\s|\.|$)/iu.test(category) ? category : `Кат ${category}`;
  return item.priceFormat.name || item.priceFormat.code;
};

const downloadNameFromDisposition = (value: string | null, fallback: string) => {
  if (!value) return fallback;
  const match = value.match(/filename\*=UTF-8''([^;]+)/i);
  return match ? decodeURIComponent(match[1]) : fallback;
};

export function ReportsTab({ branch, selectedFormatCode, priceFormats }: ReportsTabProps) {
  const [activeTab, setActiveTab] = useState<ReportType>('rank-1');
  const [branchFilter, setBranchFilter] = useState(branch || priceFormats[0]?.branch || '');
  const [draftPreviousActivationDate, setDraftPreviousActivationDate] = useState('');
  const [draftCurrentActivationDate, setDraftCurrentActivationDate] = useState('');
  const [appliedPreviousActivationDate, setAppliedPreviousActivationDate] = useState('');
  const [appliedCurrentActivationDate, setAppliedCurrentActivationDate] = useState('');
  const [contextOptions, setContextOptions] = useState<ReportContextOption[]>([]);
  const [selectedFormatIds, setSelectedFormatIds] = useState<string[]>([]);
  const [appliedContexts, setAppliedContexts] = useState<AppliedContext[]>([]);
  const [contextsBranch, setContextsBranch] = useState('');
  const [previewResult, setPreviewResult] = useState<PreviewResult | null>(null);
  const [q, setQ] = useState('');
  const [page, setPage] = useState(1);
  const [isLoadingContexts, setIsLoadingContexts] = useState(false);
  const [isExporting, setIsExporting] = useState(false);
  const [error, setError] = useState('');
  const dateSelection = useRef<{
    branch: string;
    edited: boolean;
    restore: SavedReportDates | null;
  } | null>(null);
  const limit = 100;

  const branchOptions = useMemo(
    () => Array.from(new Set(priceFormats.map((format) => format.branch).filter(Boolean))).sort((a, b) => a.localeCompare(b, 'ru-RU')),
    [priceFormats]
  );

  const availableContextOptions = useMemo(
    () => contextOptions.filter((item) => item.availableActivationDates?.includes(draftCurrentActivationDate) || item.priceLists.some((priceList) => priceList.activationDate === draftCurrentActivationDate)),
    [draftCurrentActivationDate, contextOptions]
  );

  const availableContextIds = useMemo(() => new Set(availableContextOptions.map(contextId)), [availableContextOptions]);

  const selectedContexts = useMemo(
    () => selectedFormatIds.map((priceFormatId) => ({ priceFormatId })),
    [selectedFormatIds]
  );

  const availableActivationDates = useMemo(() => {
    const selected = contextOptions.filter((item) => selectedFormatIds.includes(contextId(item)));
    const source = selected.length ? selected : contextOptions;
    return Array.from(new Set(source.flatMap(activationDatesFor)))
      .sort()
      .reverse();
  }, [contextOptions, selectedFormatIds]);

  const invalidDatePair = Boolean(
    draftPreviousActivationDate && draftCurrentActivationDate && draftPreviousActivationDate >= draftCurrentActivationDate
  );

  const contextsReady = useMemo(
    () => contextsBranch === branchFilter && appliedContexts.every((item) => contextOptions.some((option) => contextId(option) === String(item.priceFormatId))),
    [appliedContexts, branchFilter, contextOptions, contextsBranch]
  );

  // Keep the descriptor stable across renders, including while the query is debounced.
  // A new descriptor also distinguishes repeated requests with the same parameters.
  const previewRequest = useMemo<PreviewRequest | null>(() => {
    if (isLoadingContexts || !branchFilter || !appliedCurrentActivationDate || !appliedContexts.length || !contextsReady) return null;
    return {
      url: `/api/reports/${endpointFor(activeTab)}/query`,
      body: JSON.stringify(requestBody(branchFilter, appliedCurrentActivationDate, appliedPreviousActivationDate, appliedContexts, q, page, limit)),
    };
  }, [activeTab, appliedCurrentActivationDate, appliedPreviousActivationDate, appliedContexts, branchFilter, contextsReady, isLoadingContexts, page, q, limit]);
  const currentPreview = previewResult?.request === previewRequest ? previewResult : null;
  const payload = currentPreview?.payload;
  const isLoading = previewRequest !== null && currentPreview === null;

  const quickContextLabels = useMemo(() => {
    const labels = new Map<string, string>();
    const baseLabels = availableContextOptions.map((item) => [contextId(item), contextBaseLabel(item)] as const);
    const counts = baseLabels.reduce<Record<string, number>>((acc, [, label]) => {
      acc[label] = (acc[label] || 0) + 1;
      return acc;
    }, {});
    availableContextOptions.forEach((item) => {
      const id = contextId(item);
      const base = contextBaseLabel(item);
      labels.set(id, counts[base] > 1 ? `${base} (${item.priceFormat.code})` : base);
    });
    return labels;
  }, [availableContextOptions]);

  const toggleFormat = (formatId: string) => {
    setSelectedFormatIds((current) => (current.includes(formatId) ? current.filter((id) => id !== formatId) : [...current, formatId]));
  };

  const selectAll = () => setSelectedFormatIds(availableContextOptions.map(contextId));
  const clearAll = () => setSelectedFormatIds([]);

  const togglePreviewContext = (item: ReportContextOption) => {
    const id = contextId(item);
    if (!item.priceLists.some((priceList) => priceList.activationDate === draftCurrentActivationDate)) return;
    toggleFormat(id);
  };

  useEffect(() => {
    if (branch) setBranchFilter(branch);
  }, [branch]);

  useEffect(() => {
    const prior = dateSelection.current;
    if (!prior || prior.branch !== branchFilter) {
      if (prior) {
        try {
          sessionStorage.removeItem(manualDatesKey);
        } catch {
          // A branch change can still reset the in-memory selection.
        }
      }
      dateSelection.current = { branch: branchFilter, edited: false, restore: prior ? null : readSavedReportDates(branchFilter) };
      setContextOptions([]);
      setSelectedFormatIds([]);
      setAppliedContexts([]);
      setDraftCurrentActivationDate('');
      setDraftPreviousActivationDate('');
      setAppliedCurrentActivationDate('');
      setAppliedPreviousActivationDate('');
      setContextsBranch('');
      setPreviewResult(null);
      setPage(1);
    }
    const selection = dateSelection.current;
    if (!selection || !branchFilter) {
      setIsLoadingContexts(false);
      return;
    }
    const controller = new AbortController();
    const loadContexts = async () => {
      setError('');
      setIsLoadingContexts(true);
      const res = await fetch(`/api/reports/contexts?branch=${encodeURIComponent(branchFilter)}`, { signal: controller.signal });
      const text = await res.text();
      const data = parseJsonOrNull(text);
      if (!res.ok) throw new Error(data?.detail || text || 'Не удалось загрузить параметры отчёта');
      const rows: ReportContextOption[] = Array.isArray(data) ? data : [];
      if (controller.signal.aborted) return;
      setContextOptions(rows);
      setContextsBranch(branchFilter);

      if (selection.edited) return;
      const saved = selection.restore;
      selection.restore = null;
      const restoredIds = saved?.formatIds.filter((id) => rows.some((row) => contextId(row) === id)) || [];
      if (saved && restoredIds.length) {
        selection.edited = true;
        setDraftCurrentActivationDate(saved.current);
        setDraftPreviousActivationDate(saved.previous);
        setAppliedCurrentActivationDate(saved.current);
        setAppliedPreviousActivationDate(saved.previous);
        setSelectedFormatIds(restoredIds);
        setAppliedContexts(restoredIds.map((priceFormatId) => ({ priceFormatId })));
        return;
      }

      const datedRows = rows.filter((row) => activationDatesFor(row).length);
      const dates = [...new Set(datedRows.flatMap(activationDatesFor))].sort().reverse();
      const commonDates = dates.filter((value) => datedRows.every((row) => activationDatesFor(row).includes(value)));
      // When all formats have no date in common, start with those on the newest available date.
      const targetDate = commonDates[0] || dates[0] || '';
      const defaultRows = datedRows.filter((row) => activationDatesFor(row).includes(targetDate));
      const ids = defaultRows.map(contextId);
      const preferred = defaultRows.find((row) => row.priceFormat.code === selectedFormatCode);
      const defaultIds = preferred ? [contextId(preferred), ...ids.filter((id) => id !== contextId(preferred))] : ids;
      const previousDate = dates.find((value) => value < targetDate && defaultRows.every((row) => activationDatesFor(row).includes(value))) || '';
      setDraftCurrentActivationDate(targetDate);
      setDraftPreviousActivationDate(previousDate);
      setAppliedCurrentActivationDate(targetDate);
      setAppliedPreviousActivationDate(previousDate);
      setSelectedFormatIds(defaultIds);
      setAppliedContexts(defaultIds.map((priceFormatId) => ({ priceFormatId })));
      setPage(1);
    };
    loadContexts()
      .catch((err) => {
        if (!controller.signal.aborted && err?.name !== 'AbortError') setError(err?.message || 'Не удалось загрузить параметры отчёта');
      })
      .finally(() => {
        if (!controller.signal.aborted) setIsLoadingContexts(false);
      });
    return () => controller.abort();
  }, [branchFilter, selectedFormatCode]);

  useEffect(() => {
    if (!previewRequest) return;
    const controller = new AbortController();
    const timer = window.setTimeout(async () => {
      setError('');
      try {
        const res = await fetch(previewRequest.url, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: previewRequest.body,
          signal: controller.signal,
        });
        const text = await res.text();
        if (controller.signal.aborted) return;
        const data = parseJsonOrNull(text);
        if (!res.ok) throw new Error(data?.detail || text || 'Не удалось загрузить отчёт');
        setPreviewResult({ request: previewRequest, payload: data, error: '' });
      } catch (err: any) {
        if (!controller.signal.aborted) {
          setPreviewResult({ request: previewRequest, payload: null, error: err?.message || 'Не удалось загрузить отчёт' });
        }
      }
    }, 250);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [previewRequest]);

  useEffect(() => {
    setPage(1);
  }, [activeTab, appliedContexts, q]);

  const applySelection = () => {
    if (!draftCurrentActivationDate || invalidDatePair) return;
    if (dateSelection.current) dateSelection.current.edited = true;
    try {
      sessionStorage.setItem(manualDatesKey, JSON.stringify({
        branch: branchFilter,
        current: draftCurrentActivationDate,
        previous: draftPreviousActivationDate,
        formatIds: selectedFormatIds,
      }));
    } catch {
      // The applied selection is still available in memory.
    }
    setAppliedContexts(selectedContexts);
    setAppliedCurrentActivationDate(draftCurrentActivationDate);
    setAppliedPreviousActivationDate(draftPreviousActivationDate);
    setPage(1);
  };

  const changeCurrentActivationDate = (value: string) => {
    if (dateSelection.current) dateSelection.current.edited = true;
    setDraftCurrentActivationDate(value);
    if (draftPreviousActivationDate && draftPreviousActivationDate >= value) {
      setDraftPreviousActivationDate(availableActivationDates.find((dateValue) => dateValue < value) || '');
    }
  };

  const changePreviousActivationDate = (value: string) => {
    if (dateSelection.current) dateSelection.current.edited = true;
    setDraftPreviousActivationDate(value);
  };

  const exportExcel = async () => {
    if (isLoadingContexts || !branchFilter || !appliedCurrentActivationDate || !appliedContexts.length || !contextsReady) return;
    setIsExporting(true);
    setError('');
    try {
      const res = await fetch(`/api/reports/${endpointFor(activeTab)}/export.xlsx`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(requestBody(branchFilter, appliedCurrentActivationDate, appliedPreviousActivationDate, appliedContexts, q, 1, limit)),
      });
      if (!res.ok) {
        const text = await res.text();
        const data = parseJsonOrNull(text);
        throw new Error(data?.detail || text || 'Не удалось выгрузить Excel');
      }
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = downloadNameFromDisposition(res.headers.get('Content-Disposition'), activeTab === 'rank-1' ? 'rank-1.xlsx' : 'decreases.xlsx');
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    } catch (err: any) {
      setError(err?.message || 'Не удалось выгрузить Excel');
    } finally {
      setIsExporting(false);
    }
  };

  const totalPages = Math.max(1, Math.ceil((payload?.total || 0) / limit));
  const isRank = activeTab === 'rank-1';
  const emptyText = isLoadingContexts
    ? 'Загружаем параметры отчёта...'
    : !availableContextOptions.length
      ? 'Для филиала нет доступных ценовых форматов с расчётами.'
      : !appliedContexts.length
    ? 'Выберите ценовые форматы и примените параметры отчёта.'
    : isRank
      ? 'Для выбранных расчётов позиций Ранг 1 не найдено.'
      : 'Для выбранных расчётов снижений не найдено.';

  return (
    <div className="generated-workspace reports-workspace">
      <section className="generated-panel reports-params-panel">
        <div className="card-title-row">
          <div>
            <div className="eyebrow">Отчёты</div>
            <h3>Параметры отчёта</h3>
          </div>
          <Button onClick={applySelection} disabled={!selectedContexts.length || !draftCurrentActivationDate || invalidDatePair}>
            Применить
          </Button>
        </div>

        <div className="reports-params-grid">
          <label className="reports-field">
            <span>Филиал</span>
            <Select value={branchFilter} onValueChange={setBranchFilter}>
              <SelectTrigger><SelectValue placeholder="Филиал" /></SelectTrigger>
              <SelectContent>
                {branchOptions.map((item) => <SelectItem key={item} value={item}>{item}</SelectItem>)}
              </SelectContent>
            </Select>
          </label>

          <div className="reports-date-comparison">
            <div className="reports-field-label"><span>Дата сравнения</span></div>
            <div className="reports-date-pair">
              <label className="reports-field">
                <span>Предыдущая дата</span>
                <Select value={draftPreviousActivationDate} onValueChange={changePreviousActivationDate}>
                  <SelectTrigger><SelectValue placeholder="Предыдущая дата">{formatActivationDate(draftPreviousActivationDate) || undefined}</SelectValue></SelectTrigger>
                  <SelectContent>
                    {availableActivationDates.filter((dateValue) => !draftCurrentActivationDate || dateValue < draftCurrentActivationDate).map((dateValue) => (
                      <SelectItem key={dateValue} value={dateValue}>{formatActivationDate(dateValue)}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </label>
              <span className="reports-date-arrow" aria-hidden="true">→</span>
              <label className="reports-field">
                <span>Текущая дата</span>
                <Select value={draftCurrentActivationDate} onValueChange={changeCurrentActivationDate}>
                  <SelectTrigger><SelectValue placeholder="Текущая дата">{formatActivationDate(draftCurrentActivationDate) || undefined}</SelectValue></SelectTrigger>
                  <SelectContent>
                    {availableActivationDates.map((dateValue) => (
                      <SelectItem key={dateValue} value={dateValue}>{formatActivationDate(dateValue)}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </label>
            </div>
            <small>Сравнение выполняется по датам начала действия прайс-листов.</small>
            {invalidDatePair ? <div className="reports-validation">Предыдущая дата должна быть раньше текущей.</div> : null}
          </div>

          <div className="reports-format-picker">
            <div className="reports-field-label">
              <span>Категория / ценовой формат</span>
              <div className="reports-inline-actions">
                <Button type="button" variant="ghost" size="sm" onClick={selectAll}><CheckSquare className="mr-1 h-4 w-4" />Выбрать все</Button>
                <Button type="button" variant="ghost" size="sm" onClick={clearAll}><Square className="mr-1 h-4 w-4" />Очистить</Button>
              </div>
            </div>
            <div className="reports-format-list">
              {contextOptions.map((item) => {
                const id = String(item.priceFormat.id);
                const latestForDate = (item.latestPriceListsByActivationDate || item.priceLists).find((priceList) => priceList.activationDate === draftCurrentActivationDate);
                const disabled = !latestForDate;
                return (
                  <label key={id} className={`reports-format-row ${disabled ? 'disabled' : ''}`}>
                    <input type="checkbox" checked={selectedFormatIds.includes(id)} disabled={disabled} onChange={() => toggleFormat(id)} />
                    <span>
                      <strong>{item.priceFormat.name || item.priceFormat.code}</strong>
                      <em>{item.priceFormat.code} · {item.priceFormat.sapCategory || 'без SAP категории'} · {latestForDate?.number || 'нет расчёта на дату'}</em>
                    </span>
                  </label>
                );
              })}
              {!contextOptions.length ? <div className="dashboard-empty">Для филиала нет доступных ценовых форматов.</div> : null}
            </div>
          </div>
        </div>

        <div className="reports-calculation-list">
          {selectedFormatIds.map((formatId) => {
            const option = contextOptions.find((item) => String(item.priceFormat.id) === formatId);
            if (!option) return null;
            const dateLists = option.latestPriceListsByActivationDate || option.priceLists;
            const latestForDate = dateLists.find((item) => item.activationDate === draftCurrentActivationDate);
            const previousForDate = dateLists.find((item) => item.activationDate === draftPreviousActivationDate);
            return (
              <div key={formatId} className="reports-calculation-row">
                <span>{option.priceFormat.code}</span>
                <strong>{latestForDate ? `${latestForDate.number} · ${formatActivationDate(latestForDate.activationDate)} · ${fmtNumber(latestForDate.skuCount, 0)} SKU` : `нет прайса за ${formatActivationDate(draftCurrentActivationDate)}`}</strong>
                {draftPreviousActivationDate && !previousForDate ? <em className="reports-warning">Нет прайса за {formatActivationDate(draftPreviousActivationDate)}</em> : null}
              </div>
            );
          })}
        </div>
      </section>

      {availableContextOptions.length ? (
        <div className="reports-inline-actions">
          {availableContextOptions.map((item) => {
            const id = contextId(item);
            const active = selectedFormatIds.includes(id);
            return (
              <Button key={id} type="button" size="sm" variant={active ? 'default' : 'outline'} onClick={() => togglePreviewContext(item)}>
                {active ? '✓ ' : ''}{quickContextLabels.get(id) || contextBaseLabel(item)}
              </Button>
            );
          })}
        </div>
      ) : null}

      {payload?.context ? (
        <section className="generated-panel reports-context-panel">
          <div className="generated-summary reports-summary">
            <Metric label="Филиал" value={payload.context.branch || '—'} />
            <Metric label="Период сравнения" value={`${formatActivationDate(payload.context.previousActivationDate || appliedPreviousActivationDate) || '—'} → ${formatActivationDate(payload.context.currentActivationDate || payload.context.activationDate || appliedCurrentActivationDate) || '—'}`} />
            <Metric label="Форматов" value={fmtNumber(payload.context.selectedFormatCount || 0, 0)} />
            <Metric label={isRank ? 'Ранг 1' : 'Снижений'} value={fmtNumber(isRank ? payload.summary?.totalRank1 ?? 0 : payload.summary?.totalDecreases ?? 0, 0)} />
            <Metric label={isRank ? 'Доля' : 'Среднее снижение'} value={isRank ? fmtPercent(payload.summary?.sharePercent ?? 0) : fmtPercent(payload.summary?.averageDecreasePercent ?? 0)} />
          </div>
          <div className="reports-context-list">
            {payload.context.contexts.map((item) => (
              <div key={`${item.priceFormatId}-${item.priceListNumber}`} className="reports-context-card">
                <strong>{item.priceFormatName || item.priceFormatCode}</strong>
                <span>{item.customerCategory || '—'} · {item.currentPriceListNumber || item.priceListNumber || 'нет текущего прайса'} · действует с {formatActivationDate(item.currentActivationDate || item.requestedCurrentActivationDate || appliedCurrentActivationDate)} · создан {item.calculatedAtDisplay || '—'}</span>
                {item.previousPriceListNumber ? <em>Предыдущий расчёт: {item.previousPriceListNumber} · {formatActivationDate(item.previousActivationDate || '')}</em> : null}
                {item.warnings?.map((warning) => <em key={warning} className="reports-warning">{warning}</em>)}
              </div>
            ))}
          </div>
        </section>
      ) : null}

      {error || currentPreview?.error ? <div className="dashboard-alert">{error || currentPreview?.error}</div> : null}

      <Tabs value={activeTab} onValueChange={(value) => setActiveTab(value as ReportType)} className="w-full">
        <TabsList className="w-full justify-start border-b border-gray-200 rounded-none h-auto p-0 bg-transparent">
          <TabsTrigger value="rank-1" className="rounded-none border-b border-transparent data-[state=active]:border-blue-600 data-[state=active]:bg-transparent data-[state=active]:shadow-none data-[state=active]:text-blue-700 px-4 py-2">Ранг 1</TabsTrigger>
          <TabsTrigger value="decreases" className="rounded-none border-b border-transparent data-[state=active]:border-blue-600 data-[state=active]:bg-transparent data-[state=active]:shadow-none data-[state=active]:text-blue-700 px-4 py-2">Снижение</TabsTrigger>
        </TabsList>

        <TabsContent value={activeTab} className="m-0 pt-4">
          <section className="generated-panel">
            <div className="card-title-row">
              <div className="generated-search">
                <Search className="h-4 w-4" />
                <Input value={q} onChange={(event) => setQ(event.target.value)} placeholder="Поиск по материалу, названию, производителю" />
              </div>
              <div className="reports-inline-actions">
                {q ? <Button variant="ghost" onClick={() => setQ('')}><X className="mr-2 h-4 w-4" />Очистить</Button> : null}
                <Button variant="outline" onClick={exportExcel} disabled={isLoadingContexts || !appliedContexts.length || !contextsReady || isExporting}>
                  <Download className="mr-2 h-4 w-4" />Excel
                </Button>
              </div>
            </div>

            {isLoading ? (
              <div className="dashboard-empty">Формируем отчёт...</div>
            ) : !payload?.items?.length ? (
              <div className="dashboard-empty">{emptyText}</div>
            ) : isRank ? (
              <ReportTable
                columns={['Ценовой формат', 'Категория клиента', 'Материал', 'Наименование', 'Производитель', 'ТОП-1500', 'Новая цена', 'Ранг 1']}
                rows={payload.items.map((row) => [row.priceFormatName || row.priceFormatCode || '—', row.customerCategory || '—', row.material, row.materialName, row.manufacturer || '—', fmtNumber(row.top1500, 0), fmtNumber(row.newPrice), row.rank])}
              />
            ) : (
              <ReportTable
                columns={['Ценовой формат', 'Регион', 'Категория клиента', 'Материал', 'Наименование', 'ТОП-1500', 'Новая цена', 'Старая цена', 'Снижение, ₸', 'Снижение, %', 'Производитель']}
                rows={payload.items.map((row) => [row.priceFormatName || row.priceFormatCode || '—', row.region || '—', row.customerCategory || '—', row.material, row.name, fmtNumber(row.top1500, 0), fmtNumber(row.newPrice), fmtNumber(row.oldPrice), fmtNumber(row.decreaseKzt), fmtPercent(row.decreasePercent), row.manufacturer || '—'])}
              />
            )}

            <div className="generated-pagination">
              <Button variant="outline" size="sm" disabled={page <= 1} onClick={() => setPage((value) => Math.max(1, value - 1))}>Назад</Button>
              <span>{page} / {totalPages} · {fmtNumber(payload?.total ?? 0, 0)} поз.</span>
              <Button variant="outline" size="sm" disabled={page >= totalPages} onClick={() => setPage((value) => Math.min(totalPages, value + 1))}>Вперёд</Button>
            </div>
          </section>
        </TabsContent>
      </Tabs>
    </div>
  );
}

function Metric({ label, value }: { label: string; value: string | number }) {
  return (
    <div className="metric-card generated-metric">
      <span>{label}</span>
      <strong>{value}</strong>
    </div>
  );
}

function ReportTable({ columns, rows }: { columns: string[]; rows: Array<Array<string | number>> }) {
  return (
    <div className="compact-table-wrap">
      <table className="compact-table">
        <thead>
          <tr>{columns.map((column) => <th key={column}>{column}</th>)}</tr>
        </thead>
        <tbody>
          {rows.map((row, rowIndex) => (
            <tr key={rowIndex}>
              {row.map((cell, cellIndex) => <td key={`${rowIndex}-${cellIndex}`}>{cell}</td>)}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
