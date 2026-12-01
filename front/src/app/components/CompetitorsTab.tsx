import { useEffect, useMemo, useRef, useState } from 'react';
import { toast } from 'sonner';
import { ChevronDown, Eye, FileDown, FileUp, Link2, RefreshCw, Search, Trash2, XCircle } from 'lucide-react';
import { Button } from './ui/button';
import { Checkbox } from './ui/checkbox';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from './ui/dialog';
import { Input } from './ui/input';
import { Popover, PopoverContent, PopoverTrigger } from './ui/popover';
import { ScrollArea } from './ui/scroll-area';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from './ui/select';
import { Tabs, TabsContent, TabsList, TabsTrigger } from './ui/tabs';
import {
  competitorFreshnessClassName,
  competitorFreshnessLabel,
  competitorLastDataReplacement,
  competitorLastSuccessfulCheck,
  competitorPriceDate,
  formatLocalDate,
  formatLocalDateTime,
  usefulSourceTimestamp,
} from '../competitorTimestamps';
import { emitDisplayFallback } from '../competitorAssignmentSources';
import {
  buildProductCatalogCandidateUrl,
  buildProductCatalogMappingPayload,
  canConfirmProductCatalogMapping,
  PRODUCT_CATALOG_ASSORTMENT_OPTIONS,
  PRODUCT_CATALOG_DEFAULT_ASSORTMENT,
  type ProductCatalogAssortment,
} from '../productCatalogMapping';
import { SUPPORTED_CITIES } from '../supportedCities';

type Platform = 'all' | 'provisor' | 'vidman';
type MappingStatus = 'all' | 'mapped' | 'review' | 'unmapped' | 'rejected' | 'no_candidates';
type PercentileSourceMode = 'emit' | 'competitor';

type CompetitorSource = {
  id: number;
  sourceName: string;
  sourceType: string;
  branchName?: string;
  competitorName?: string;
  accountLogin?: string;
  accountId?: string;
  priceDate?: string;
  itemsCount: number;
  status?: string;
  updatedAt?: string;
  sourceUpdatedAt?: string;
  refreshStatus?: string;
  refreshMessage?: string;
  lastCheckedAt?: string;
  lastSuccessAt?: string;
  lastUpdatedAt?: string;
  errorSummary?: string;
  visibleForFormatBranch?: boolean;
  branchMatchReason?: string;
  branchMismatchReason?: string;
  filialId?: string;
  name?: string;
  updateMode?: 'auto' | 'manual';
  latestManualFile?: string;
  latestManualImportAt?: string;
};

type ManualImportReport = {
  ok?: boolean;
  branch?: string;
  status?: string;
  id?: number;
  importId?: number;
  sourceKey?: string;
  mode?: string;
  fileType?: string;
  sheet?: string;
  delimiter?: string;
  encoding?: string;
  totalRows?: number;
  validRows?: number;
  invalidRows?: number;
  duplicateRows?: number;
  conflictingDuplicateSkus?: number;
  matchedRows?: number;
  unmatchedRows?: number;
  persistedRows?: number;
  checksum?: string;
  confirmationToken?: string;
  knownMatchedRows?: number;
  reviewRows?: number;
  currentPublishedRows?: number;
  headerRow?: number;
  formatVariant?: string;
  matchedProducts?: number;
  unmatchedCodes?: number;
  unmatchedProductCodes?: string[];
  invalidPrices?: number;
  requiresCompletenessOverride?: boolean;
  warnings?: string[];
  detectedSources?: number;
  sources?: Array<{
    name: string;
    stableKey: string;
    status?: string;
    validPriceRows: number;
    skuMatchedRows: number;
    skuUnmatchedRows: number;
    invalidRows: number;
    duplicateRows?: number;
    currentPublishedRows: number;
    requiresCompletenessOverride?: boolean;
  }>;
  results?: Array<{
    name: string;
    stableKey: string;
    status: string;
    rowsWritten?: number;
    matchedRows?: number;
    unmatchedRows?: number;
    error?: string;
    message?: string;
  }>;
  sampleRows?: Array<{ rowNumber: number; sku: string; name: string; price: number }>;
  errors?: Array<{ rowNumber?: number; field: string; errorCode: string; message: string }>;
};

type ManualImportHistoryRow = {
  id: number;
  status: string;
  filename: string;
  startedAt: string;
  totalRows: number;
  validRows: number;
  invalidRows: number;
  duplicateRows: number;
  matchedRows: number;
  unmatchedRows: number;
  preservedPreviousSnapshot: boolean;
  errorSummary: string;
};

type ProvisorAccount = {
  id: number;
  login: string;
  status?: string;
  price_list_count?: number;
  last_success_at?: string | null;
  run_in_morning_pipeline?: boolean;
};

type ParserDailyRun = {
  id?: number;
  businessDate?: string;
  status: string;
  emitStatus?: string | null;
  emitAttemptCount?: number;
  plkStatus?: string | null;
  suspiciousReason?: string;
  errorMessage?: string;
};

type VidmanRefreshResult = {
  status?: string;
  processedPlks?: number;
  publishedPlks?: number;
  preservedPlks?: number;
  failedPlks?: number;
  results?: Array<{
    main_id?: number;
    name?: string;
    status?: string;
    rows_written?: number;
    rows_to_publish?: number;
    skipped_reason?: string;
    error?: string;
  }>;
};

type PriceListItem = {
  provisor_id: number | null;
  provisor_goods_id?: number | null;
  filial_id: number | null;
  name: string;
  manufacturer?: string | null;
  distributor_goods_name: string;
  distributor_goods_id: string;
  distributor_price: number | null;
  stock: number | null;
  match_type?: string;
  matched_sku?: string;
};

type PercentileSource = {
  id: string;
  apiIdentity?: string;
  percentileSource?: PercentileSourceMode;
  sourceKey?: string;
  name: string;
  region: string;
  competitor: string;
  scope?: string;
  percentile: number;
  skuCount: number;
  sourceCount: number;
  generatedAt: string;
};

type PercentileBrowserRow = {
  productId: number;
  sku: string;
  productName: string;
  manufacturer: string;
  globalRating: number | null;
  localRating: number | null;
  percentiles: Record<string, number | null>;
  branchPrices: Record<string, number | null>;
  competitorCount: number;
  status: string;
  hasPercentile: boolean;
  hasCompetitors: boolean;
};

type PercentileGroup = {
  id: string;
  apiIdentity?: string;
  sourceKey?: string;
  region: string;
  competitor: string;
  scope?: string;
  name: string;
};

type PercentilePriceColumn = {
  id: number;
  label: string;
};

type PercentileSummary = {
  totalProducts: number;
  productsWithPercentile: number;
  productsWithoutPercentile: number;
  productsWithCompetitors: number;
  productsWithoutCompetitors: number;
  coveragePercent: number;
};

type PercentilePayload = {
  items: PercentileBrowserRow[];
  summary: PercentileSummary;
  total: number;
  page: number;
  pageSize: number;
  pageCount: number;
  percentiles: number[];
  groups: PercentileGroup[];
  selectedRegion: string;
  selectedCompetitor: string;
  selectedSourceKey?: string;
  selectedApiIdentity?: string;
  percentileSource?: PercentileSourceMode;
  percentileSourceLabel?: string;
  requiresCompetitor?: boolean;
  regional?: boolean;
  priceColumns: PercentilePriceColumn[];
};

type CodeMappingMetric = {
  platform: Platform;
  total: number;
  mapped: number;
  review?: number;
  unmapped: number;
  rejected: number;
  noCandidates?: number;
  coveragePercent: number;
  mappingCoveragePercent?: number;
  generatedPricingCoverage?: {
    priceListId: number | null;
    priceListNumber: string;
    total: number;
    withCompetitors: number;
    withoutCompetitors: number;
    coveragePercent: number;
  };
};

type SourceCoverage = { platform: Platform; total: number; mapped: number; coveragePercent: number };
type StockScope = {
  scope: 'branch' | 'all_branches';
  branchId?: string | null;
  activeSnapshots: Array<{
    branchId: string;
    snapshotId: number;
    sourceType: string;
    effectiveDate?: string | null;
    ageDays?: number | null;
    carriedForwardProductCount: number;
  }>;
  legacyStockIncluded: boolean;
  legacyBranches: string[];
  carriedForwardProductCount: number;
};

type CodeMappingCandidate = {
  itemId?: number | null;
  priceListId?: number | null;
  priceListName?: string;
  platform: Platform;
  matchType?: string;
  matchedSku?: string;
  sourcePrice?: number | null;
  priceDate?: string;
  confidence?: number | null;
  sourceExternalKey?: string | null;
  sourceMatchKey: string;
  sourceName: string;
  sourceManufacturer?: string;
  sourceDosageForm?: string;
  sourceNormalizedName?: string;
  ourProductId?: number | null;
  productId?: number | null;
  ourSku?: string;
  ourName?: string;
  ourManufacturer?: string;
  internalManufacturer?: string;
  matchLevel?: 'exact' | 'characteristics' | string;
  manufacturerMismatch?: boolean;
  classification?: 'auto_match' | 'manual_review' | 'no_match' | string;
  candidateSource?: 'provisor_api' | 'local_fallback' | string;
  packageCount?: number | null;
  dose?: string;
  dosageForm?: string;
  producer?: string;
  mappingConflict?: boolean;
  selectable?: boolean;
  mappedProductId?: number | null;
  mappedProductSku?: string;
  mappedProductName?: string;
  explanation?: Array<{ label: string; status: 'match' | 'warning' | 'conflict' | string; message: string }>;
};

type CodeMappingExternalMapping = {
  mappingId?: number | null;
  id?: number | null;
  platform: Platform;
  sourceKey?: string;
  sourceMatchKey?: string;
  externalId?: string;
  sourceExternalKey?: string;
  externalName?: string;
  sourceName?: string;
  externalManufacturer?: string;
  sourceManufacturer?: string;
  confidence?: number | null;
};

type CodeMappingRow = CodeMappingCandidate & {
  sku?: string;
  name?: string;
  manufacturer?: string;
  mappings?: CodeMappingExternalMapping[];
  mappingCount?: number;
  reviewCandidates?: CodeMappingCandidate[];
  productId?: number | null;
  goodsId?: string;
  sourceGoodsId?: string;
  status: Exclude<MappingStatus, 'all'>;
  mappingStatus?: Exclude<MappingStatus, 'all'> | 'no_candidates';
  mappingId?: number | null;
  candidatesCount?: number;
  candidates?: CodeMappingCandidate[];
  bestCandidate?: CodeMappingCandidate | null;
  ourProductId?: number | null;
  ourSku?: string;
  ourName?: string;
  ourManufacturer?: string;
  assignedUserId?: number | null;
  assignmentStatus?: string | null;
  isStockPriority?: boolean;
  stockRegionCount?: number;
  currentStockQty?: number;
  ambiguousProvisorIdentity?: boolean;
};

type MappingPagination = {
  page: number;
  pageSize: number;
  total: number;
  pageCount: number;
};

type ProductSearchRow = {
  productId: number;
  sku: string;
  name: string;
  manufacturer: string;
};

type JobState = {
  id: string;
  status: string;
  progress: number;
  message: string;
  result?: any;
  error?: string;
};

type ProvisorDiagnostics = {
  formatCode: string;
  branch: string;
  visibility: {
    totalProvisorGlobalPool: number;
    visibleForFormatBranch: number;
    hiddenByBranch: number;
    hiddenZeroItems: number;
    hiddenByDedupe: number;
    selectedTotal: number;
    activeTotal: number;
  };
  coverage: {
    totalProducts: number;
    productsWithProvisorGoodsId: number;
    productsWithoutProvisorGoodsId: number;
    activeProvisorPriceLists: Array<{
      id: number;
      sourceKey: string;
      accountLogin: string;
      branchName: string;
      competitorName: string;
      itemsCount: number;
    }>;
    matchTypeDistribution: Array<{ matchType: string; rows: number }>;
    unmatchedRowsWithGoodsId: number;
    unmatchedRowsWhoseGoodsIdExistsInProduct: number;
  };
  referenceFilialCoverage: {
    referenceFilialId: number;
    rowsTotal: number;
    rowsWithGoodsId: number;
    distributorGoodsIdMatchedProducts: number;
    skuNotFound: number;
    topSkuNotFoundExamples: Array<{
      sourceKey: string;
      accountLogin: string;
      goodsId: number | null;
      distributorGoodsId: string;
      name: string;
    }>;
  };
};

type Props = {
  formatCode: string;
  branch: string;
  currentUser: { id: number; role: string; displayName: string };
};

type CompetitorsInternalTab = 'price-lists' | 'percentiles' | 'mappings';

const parseJsonOrNull = (text: string) => {
  try {
    return text ? JSON.parse(text) : null;
  } catch {
    return null;
  }
};

const fmtNumber = (value: number | null | undefined) => {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return '—';
  return Number(value).toLocaleString('ru-RU');
};

const platformLabel = (platform: Platform) => (platform === 'all' ? 'Все источники' : platform === 'provisor' ? 'Provisor' : 'Vidman');
const sourcePlatformLabel = (platform?: Platform | string | null) =>
  platform === 'vidman' ? 'VIDMAN' : 'PROVISOR';

const refreshStatusLabel = (row: CompetitorSource) => {
  const raw = String(row.refreshStatus || row.status || '').split(';', 1)[0].trim().toLowerCase();
  if (raw === 'auth_error') return 'Ошибка авторизации';
  return competitorFreshnessLabel({ ...row, status: raw });
};

const backendErrorText = (data: any, text: string, fallback: string) => {
  if (typeof data?.detail === 'string' && data.detail.trim()) return data.detail;
  if (Array.isArray(data?.detail)) {
    const messages = data.detail
      .map((item: any) => typeof item?.msg === 'string' ? item.msg : '')
      .filter(Boolean);
    if (messages.length) return messages.join('; ');
  }
  return text.trim() || fallback;
};

const vidmanStatusLabel = (status?: string | null) => {
  const labels: Record<string, string> = {
    ready: 'Готов к импорту',
    skipped_empty: 'Пропущен — нет цен',
    skipped_empty_existing_preserved: 'Пропущен — сохранены текущие данные',
    success: 'Успешно',
    partial_success: 'Завершено с предупреждениями',
    failed: 'Ошибка',
    error: 'Ошибка',
    blocked: 'Заблокирован',
    created: 'Создан',
    updated: 'Обновлён',
  };
  const key = String(status || '').trim().toLowerCase();
  return labels[key] || status || '—';
};

const localizeVidmanMessage = (message?: string | null) => {
  const text = String(message || '').trim();
  const labels: Record<string, string> = {
    'No valid prices found; source was not created or updated.': 'Валидные цены не найдены; ПЛК не был создан или обновлён.',
    'file is too large': 'Файл превышает допустимый размер.',
    'empty file': 'Выбранный файл пуст.',
    'only .xlsx and .xls Vidman files are supported': 'Поддерживаются только файлы Vidman в форматах XLSX и XLS.',
    'Legacy .xls parsing failed and LibreOffice conversion is unavailable.': 'Не удалось обработать устаревший XLS-файл: конвертация LibreOffice недоступна.',
    'file checksum does not match the confirmed preview': 'Файл изменился после предпросмотра. Выполните предпросмотр ещё раз.',
    'another Vidman file import is already running for this branch': 'Для этого филиала уже выполняется импорт Vidman.',
    no_internal_sku_matches: 'Не найдено совпадений по кодам товаров.',
    completeness_override_required: 'Требуется подтверждение загрузки неполного набора данных.',
  };
  return labels[text] || text;
};

const refreshStatusClass = (row: CompetitorSource) => {
  const label = refreshStatusLabel(row);
  if (label === 'Ошибка авторизации') return 'bad';
  return competitorFreshnessClassName({ ...row, status: String(row.refreshStatus || row.status || '').split(';', 1)[0].trim().toLowerCase() });
};

const statusLabel = (status: MappingStatus) => {
  if (status === 'mapped') return 'Сопоставлено';
  if (status === 'review') return 'Требуют проверки';
  if (status === 'unmapped') return 'Без сопоставления';
  if (status === 'rejected') return 'Отклоненные';
  if (status === 'no_candidates') return 'Нет кандидатов';
  return 'Все';
};

const catalogStatusLabel = (row: CodeMappingRow) => {
  const status = row.status || row.mappingStatus;
  if (status === 'mapped') return 'Сопоставлено';
  if (status === 'review') return 'Требуют проверки';
  if (status === 'rejected') return 'Отклонен';
  if (row.mappingStatus === 'no_candidates') return 'Нет кандидатов';
  const candidateCount = row.candidates?.length || 0;
  if (candidateCount) return `Кандидаты: ${candidateCount}`;
  return 'Без сопоставления';
};

const catalogStatusClass = (row: CodeMappingRow) => {
  if (row.mappingStatus === 'no_candidates') return '';
  return statusPillClass(row.status);
};

const statusPillClass = (status: CodeMappingRow['status']) => {
  if (status === 'mapped') return 'ok';
  if (status === 'rejected') return 'bad';
  return 'warn';
};

const candidateQueryForRow = (row: CodeMappingRow) =>
  [row.name || row.ourName, row.manufacturer || row.ourManufacturer].filter(Boolean).join(' ').trim();

const rowPlatformForMapping = (row?: CodeMappingRow | null): Exclude<Platform, 'all'> => {
  const platform = row?.bestCandidate?.platform || row?.reviewCandidates?.[0]?.platform || row?.candidates?.[0]?.platform || row?.mappings?.[0]?.platform || row?.platform;
  return platform === 'vidman' ? 'vidman' : 'provisor';
};

const mappingSummary = (row: CodeMappingRow) => {
  const mappings = row.mappings || [];
  if (!mappings.length) return '—';
  const ids = mappings.slice(0, 2).map((item) => `${platformLabel(item.platform)}: ${item.externalId || item.sourceExternalKey || item.sourceMatchKey || item.sourceKey || '—'}`);
  return mappings.length > 2 ? `${ids.join(', ')} +${mappings.length - 2}` : ids.join(', ');
};

const primaryMapping = (row: CodeMappingRow) => row.mappings?.[0] || null;

const isProductCatalogMappingRow = (row?: CodeMappingRow | null) =>
  Boolean(row && (row.sku || row.name || row.reviewCandidates || row.candidates || row.mappings));

function PercentileBrowser({
  rows,
  summary,
  total,
  page,
  pageCount,
  groups,
  percentileSource,
  selectedRegion,
  selectedCompetitor,
  selectedSourceKey,
  selectedApiIdentity,
  priceColumns,
  percentileNumbers,
  search,
  percentileFilter,
  competitorFilter,
  sort,
  direction,
  onSearch,
  onPercentileFilter,
  onCompetitorFilter,
  onPercentileSource,
  onSort,
  onDirection,
  onRegion,
  onCompetitor,
  onSourceKey,
  onPage,
  onExport,
}: {
  rows: PercentileBrowserRow[];
  summary: PercentileSummary;
  total: number;
  page: number;
  pageCount: number;
  groups: PercentileGroup[];
  percentileSource: PercentileSourceMode;
  selectedRegion: string;
  selectedCompetitor: string;
  selectedSourceKey?: string;
  selectedApiIdentity?: string;
  priceColumns: PercentilePriceColumn[];
  percentileNumbers: number[];
  search: string;
  percentileFilter: string;
  competitorFilter: string;
  sort: string;
  direction: 'asc' | 'desc';
  onSearch: (value: string) => void;
  onPercentileFilter: (value: string) => void;
  onCompetitorFilter: (value: string) => void;
  onPercentileSource: (value: PercentileSourceMode) => void;
  onSort: (value: string) => void;
  onDirection: (value: 'asc' | 'desc') => void;
  onRegion: (value: string) => void;
  onCompetitor: (value: string) => void;
  onSourceKey: (value: string) => void;
  onPage: (value: number | ((current: number) => number)) => void;
  onExport: (fmt: 'csv' | 'xlsx') => void;
}) {
  const cards = [
    ['Всего товаров', summary.totalProducts],
    ['Персентиль рассчитан', summary.productsWithPercentile],
    ['Без данных', summary.productsWithoutPercentile],
    ['С конкурентами', summary.productsWithCompetitors],
    ['Без конкурентов', summary.productsWithoutCompetitors],
    ['Покрытие', `${fmtNumber(summary.coveragePercent)}%`],
  ];
  const groupOptions = groups.filter((group) => group.scope !== 'kazakhstan');
  const isCompetitorSource = percentileSource === 'competitor';
  const selectedGroupId = isCompetitorSource
    ? selectedApiIdentity || groupOptions.find((group) => group.sourceKey === selectedSourceKey)?.apiIdentity || '__none__'
    : selectedSourceKey || groupOptions.find((group) => group.region === selectedRegion && group.competitor === selectedCompetitor)?.sourceKey || '__none__';
  const competitors = Array.from(
    new Set(groups.filter((group) => !selectedRegion || group.region === selectedRegion).map((group) => group.competitor).filter(Boolean))
  );

  return (
    <div className="space-y-4">
      <div className="grid grid-cols-1 gap-3 md:grid-cols-3 xl:grid-cols-6">
        {cards.map(([label, value]) => (
          <div key={String(label)} className="admin-card p-4">
            <div className="text-xs font-medium uppercase tracking-wide text-gray-500">{label}</div>
            <div className="mt-2 text-2xl font-semibold tabular-nums text-gray-900">{value}</div>
          </div>
        ))}
      </div>

      <div className="admin-card p-4">
        <div className="mb-3 grid grid-cols-1 gap-3 md:grid-cols-3">
          <Select value={percentileSource} onValueChange={(value) => onPercentileSource(value as PercentileSourceMode)}>
            <SelectTrigger><SelectValue placeholder="Percentile Source" /></SelectTrigger>
            <SelectContent>
              <SelectItem value="emit">Emit</SelectItem>
              <SelectItem value="competitor">Regular competitors</SelectItem>
            </SelectContent>
          </Select>
          {!isCompetitorSource ? (
          <Select value={selectedGroupId} onValueChange={(value) => onSourceKey(value === '__none__' ? '' : value)}>
            <SelectTrigger><SelectValue placeholder="Регион" /></SelectTrigger>
            <SelectContent>
              {groupOptions.length ? groupOptions.map((group) => (
                <SelectItem key={group.id} value={group.sourceKey || group.id}>
                  {emitDisplayFallback(group.sourceKey, group.name || group.region)}
                </SelectItem>
              )) : <SelectItem value="__none__">Нет регионов</SelectItem>}
            </SelectContent>
          </Select>
          ) : (
            <div className="flex h-10 items-center rounded-md border border-gray-200 bg-gray-50 px-3 text-sm text-gray-600">Global percentile set</div>
          )}
          <Select value={selectedCompetitor || '__none__'} onValueChange={(value) => onCompetitor(value === '__none__' ? '' : value)}>
            <SelectTrigger><SelectValue placeholder="Конкурент" /></SelectTrigger>
            <SelectContent>
              {competitors.length ? competitors.map((competitor) => (
                <SelectItem key={competitor} value={competitor}>{competitor}</SelectItem>
              )) : <SelectItem value="__none__">Нет конкурентов</SelectItem>}
            </SelectContent>
          </Select>
        </div>
        <div className="grid grid-cols-1 gap-3 lg:grid-cols-[minmax(220px,1fr)_180px_180px_180px_140px_auto]">
          <div className="relative">
            <Search className="pointer-events-none absolute left-3 top-2.5 h-4 w-4 text-gray-400" />
            <Input value={search} onChange={(event) => onSearch(event.target.value)} placeholder="SKU или название" className="pl-9" />
          </div>
          <Select value={percentileFilter} onValueChange={onPercentileFilter}>
            <SelectTrigger><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value="all">Все персентили</SelectItem>
              <SelectItem value="has_percentile">Есть персентиль</SelectItem>
              <SelectItem value="no_percentile">Нет персентиля</SelectItem>
            </SelectContent>
          </Select>
          <Select value={competitorFilter} onValueChange={onCompetitorFilter}>
            <SelectTrigger><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value="all">Все конкуренты</SelectItem>
              <SelectItem value="has_competitors">Есть конкуренты</SelectItem>
              <SelectItem value="no_competitors">Нет конкурентов</SelectItem>
            </SelectContent>
          </Select>
          <Select value={sort} onValueChange={onSort}>
            <SelectTrigger><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value="sku">SKU</SelectItem>
              <SelectItem value="name">Название</SelectItem>
              <SelectItem value="percentile">Персентиль</SelectItem>
              <SelectItem value="competitor_count">Количество конкурентов</SelectItem>
              <SelectItem value="status">Статус</SelectItem>
            </SelectContent>
          </Select>
          <Select value={direction} onValueChange={(value) => onDirection(value as 'asc' | 'desc')}>
            <SelectTrigger><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value="asc">По возрастанию</SelectItem>
              <SelectItem value="desc">По убыванию</SelectItem>
            </SelectContent>
          </Select>
          <div className="flex gap-2">
            <Button variant="outline" onClick={() => onExport('csv')}>
              <FileDown className="mr-2 h-4 w-4" />
              CSV
            </Button>
            <Button variant="outline" onClick={() => onExport('xlsx')}>
              <FileDown className="mr-2 h-4 w-4" />
              XLSX
            </Button>
          </div>
        </div>
      </div>

      <div className="text-sm text-gray-600">
        Percentile Source: <span className="font-medium text-gray-900">{isCompetitorSource ? 'Regular competitors' : 'Emit'}</span>
        {' · '}
        Scope: <span className="font-medium text-gray-900">{isCompetitorSource ? 'Global' : (selectedRegion || '—')}</span>
        {' · '}
        Competitor: <span className="font-medium text-gray-900">{selectedCompetitor || '—'}</span>
      </div>

      {import.meta.env.DEV && isCompetitorSource ? (
        <div className="rounded-md border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800">
          [REGULAR_PERCENTILE_SELECTION] displayedGroup={selectedCompetitor || '—'} apiIdentity={selectedApiIdentity || '—'} requestSourceKey=— requestCompetitor=— page={page}
        </div>
      ) : null}

      <div className="admin-table-card">
        <div className="flex items-center justify-between border-b border-gray-100 px-4 py-3 text-sm text-gray-600">
          <span>Показано {fmtNumber(rows.length)} из {fmtNumber(total)} · {selectedRegion || '—'} / {selectedCompetitor || '—'}</span>
          <div className="flex items-center gap-2">
            <Button variant="outline" size="sm" disabled={page <= 1} onClick={() => onPage((current) => Math.max(1, current - 1))}>Назад</Button>
            <span className="tabular-nums">{page} / {Math.max(1, pageCount)}</span>
            <Button variant="outline" size="sm" disabled={!pageCount || page >= pageCount} onClick={() => onPage((current) => current + 1)}>Вперед</Button>
          </div>
        </div>
        <div className="overflow-x-auto">
          <table className="admin-table">
            <thead>
              <tr>
                <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">SKU</th>
                <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Наименование</th>
                <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Производитель</th>
                <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Глобальный рейтинг</th>
                <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Локальный рейтинг</th>
                {priceColumns.map((column) => (
                  <th key={`price-${column.id}`} className="px-4 py-3 text-left text-sm font-medium text-gray-700">{column.label}</th>
                ))}
                {percentileNumbers.map((percentile) => (
                  <th key={`pct-${percentile}`} className="px-4 py-3 text-left text-sm font-medium text-gray-700">P{percentile}</th>
                ))}
                <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Количество конкурентов</th>
                <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Статус</th>
              </tr>
            </thead>
            <tbody>
              {rows.length ? rows.map((row) => (
                <tr key={row.productId}>
                  <td className="px-4 py-3 text-sm font-medium text-gray-900 tabular-nums">{row.sku}</td>
                  <td className="px-4 py-3 text-sm text-gray-900">{row.productName}</td>
                  <td className="px-4 py-3 text-sm text-gray-700">{row.manufacturer || '—'}</td>
                  <td className="px-4 py-3 text-sm text-gray-700 tabular-nums">{fmtNumber(row.globalRating)}</td>
                  <td className="px-4 py-3 text-sm text-gray-700 tabular-nums">{fmtNumber(row.localRating)}</td>
                  {priceColumns.map((column) => (
                    <td key={`price-${row.productId}-${column.id}`} className="px-4 py-3 text-sm text-gray-700 tabular-nums">{fmtNumber(row.branchPrices?.[String(column.id)])}</td>
                  ))}
                  {percentileNumbers.map((percentile) => (
                    <td key={`pct-${row.productId}-${percentile}`} className="px-4 py-3 text-sm text-gray-900 tabular-nums">{fmtNumber(row.percentiles?.[String(percentile)])}</td>
                  ))}
                  <td className="px-4 py-3 text-sm text-gray-700 tabular-nums">{fmtNumber(row.competitorCount)}</td>
                  <td className="px-4 py-3 text-sm"><span className={`status-pill ${row.hasPercentile ? 'ok' : 'warn'}`}>{row.status}</span></td>
                </tr>
              )) : (
                <tr>
                  <td colSpan={8 + priceColumns.length + percentileNumbers.length} className="px-4 py-8 text-center text-sm text-gray-500">Нет строк персентилей</td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}

export function CompetitorsTab({ formatCode, branch, currentUser }: Props) {
  const [activeTab, setActiveTab] = useState<CompetitorsInternalTab>('price-lists');
  const [sources, setSources] = useState<CompetitorSource[]>([]);
  const [sourceSearch, setSourceSearch] = useState('');
  const [sourceFilter, setSourceFilter] = useState('__all__');
  const [opened, setOpened] = useState<{ meta: any; items: PriceListItem[] } | null>(null);
  const [activeListId, setActiveListId] = useState<number | null>(null);
  const [excelFile, setExcelFile] = useState<File | null>(null);
  const [manualName, setManualName] = useState('');
  const [manualCompetitor, setManualCompetitor] = useState('');
  const [manualBranch, setManualBranch] = useState('');
  const [manualTargetId, setManualTargetId] = useState<number | null>(null);
  const [manualReport, setManualReport] = useState<ManualImportReport | null>(null);
  const [manualHistory, setManualHistory] = useState<ManualImportHistoryRow[]>([]);
  const [manualDialogOpen, setManualDialogOpen] = useState(false);
  const [vidmanDialogOpen, setVidmanDialogOpen] = useState(false);
  const [vidmanTarget, setVidmanTarget] = useState<CompetitorSource | null>(null);
  const [vidmanFile, setVidmanFile] = useState<File | null>(null);
  const [vidmanReport, setVidmanReport] = useState<ManualImportReport | null>(null);
  const [vidmanHistory, setVidmanHistory] = useState<ManualImportHistoryRow[]>([]);
  const [vidmanAllowIncomplete, setVidmanAllowIncomplete] = useState(false);
  const [vidmanPreviewLoading, setVidmanPreviewLoading] = useState(false);
  const [vidmanImportLoading, setVidmanImportLoading] = useState(false);
  const [vidmanError, setVidmanError] = useState<string | null>(null);
  const [percentiles, setPercentiles] = useState<PercentileSource[]>([]);
  const [percentileRows, setPercentileRows] = useState<PercentileBrowserRow[]>([]);
  const [percentileSummary, setPercentileSummary] = useState<PercentileSummary>({
    totalProducts: 0,
    productsWithPercentile: 0,
    productsWithoutPercentile: 0,
    productsWithCompetitors: 0,
    productsWithoutCompetitors: 0,
    coveragePercent: 0,
  });
  const [percentileTotal, setPercentileTotal] = useState(0);
  const [percentilePage, setPercentilePage] = useState(1);
  const [percentilePageCount, setPercentilePageCount] = useState(0);
  const [percentileGroups, setPercentileGroups] = useState<PercentileGroup[]>([]);
  const [percentileSource, setPercentileSource] = useState<PercentileSourceMode>('competitor');
  const [percentileRegion, setPercentileRegion] = useState('');
  const [percentileCompetitor, setPercentileCompetitor] = useState('');
  const [percentileSourceKey, setPercentileSourceKey] = useState('');
  const [percentileApiIdentity, setPercentileApiIdentity] = useState('');
  const historicalManualBranch = manualTargetId && manualBranch && !SUPPORTED_CITIES.includes(manualBranch) ? manualBranch : '';
  const [percentilePriceColumns, setPercentilePriceColumns] = useState<PercentilePriceColumn[]>([]);
  const [percentileNumbers, setPercentileNumbers] = useState<number[]>([10, 20, 30, 40, 60]);
  const [percentileSearch, setPercentileSearch] = useState('');
  const [appliedPercentileSearch, setAppliedPercentileSearch] = useState('');
  const [percentileFilter, setPercentileFilter] = useState('all');
  const [percentileCompetitorFilter, setPercentileCompetitorFilter] = useState('all');
  const [percentileSort, setPercentileSort] = useState('sku');
  const [percentileDirection, setPercentileDirection] = useState<'asc' | 'desc'>('asc');
  const [provisorDiagnostics, setProvisorDiagnostics] = useState<ProvisorDiagnostics | null>(null);
  const [provisorAccounts, setProvisorAccounts] = useState<ProvisorAccount[]>([]);
  const [parserDailyRun, setParserDailyRun] = useState<ParserDailyRun | null>(null);
  const [selectedProvisorAccountIds, setSelectedProvisorAccountIds] = useState<number[]>([]);
  const [provisorAccountSearch, setProvisorAccountSearch] = useState('');
  const [provisorAccountSelectorOpen, setProvisorAccountSelectorOpen] = useState(false);
  const [vidmanRefreshResult, setVidmanRefreshResult] = useState<VidmanRefreshResult | null>(null);

  const [mappingPlatform, setMappingPlatform] = useState<Platform>('all');
  const [mappingStatus, setMappingStatus] = useState<MappingStatus>('all');
  const [mappingFormatScope, setMappingFormatScope] = useState<'global' | 'current'>('global');
  const [sourceQuery, setSourceQuery] = useState('');
  const [productQuery, setProductQuery] = useState('');
  const [appliedSourceQuery, setAppliedSourceQuery] = useState('');
  const [appliedProductQuery, setAppliedProductQuery] = useState('');
  const [mappingPage, setMappingPage] = useState(1);
  const [mappingPagination, setMappingPagination] = useState<MappingPagination>({ page: 1, pageSize: 50, total: 0, pageCount: 0 });
  const [taskScope, setTaskScope] = useState('all');
  const [taskCounts, setTaskCounts] = useState<any>(null);
  const [matchingWorkers, setMatchingWorkers] = useState<Array<{ id: number; displayName: string }>>([]);
  const [codeRows, setCodeRows] = useState<CodeMappingRow[]>([]);
  const [metrics, setMetrics] = useState<CodeMappingMetric[]>([]);
  const [sourceCoverage, setSourceCoverage] = useState<SourceCoverage[]>([]);
  const [stockScope, setStockScope] = useState<StockScope | null>(null);
  const [ambiguousProvisorProductCount, setAmbiguousProvisorProductCount] = useState(0);
  const [mappingAssortment, setMappingAssortment] = useState<ProductCatalogAssortment>(PRODUCT_CATALOG_DEFAULT_ASSORTMENT);
  const [mappingBranch, setMappingBranch] = useState(branch || '__all__');
  const [mappingBranches, setMappingBranches] = useState<Array<{ id: string; name: string }>>([]);
  const [selectedRow, setSelectedRow] = useState<CodeMappingRow | null>(null);
  const [selectedCandidate, setSelectedCandidate] = useState<CodeMappingCandidate | null>(null);
  const [productSearch, setProductSearch] = useState('');
  const [productResults, setProductResults] = useState<ProductSearchRow[]>([]);
  const [selectedProduct, setSelectedProduct] = useState<ProductSearchRow | null>(null);
  const [externalCandidateSearch, setExternalCandidateSearch] = useState('');
  const [externalCandidateResults, setExternalCandidateResults] = useState<CodeMappingCandidate[]>([]);
  const [isLoadingCandidates, setIsLoadingCandidates] = useState(false);
  const [isSearchingExternal, setIsSearchingExternal] = useState(false);
  const [isExportingMappings, setIsExportingMappings] = useState(false);
  const [externalSearchState, setExternalSearchState] = useState<'idle' | 'success' | 'empty' | 'error' | 'timeout'>('idle');
  const [externalSearchMessage, setExternalSearchMessage] = useState('');

  const [activeJob, setActiveJob] = useState<JobState | null>(null);
  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const mappingRequestRef = useRef<AbortController | null>(null);
  const mappingRequestKeyRef = useRef('');
  const candidateRequestRef = useRef<AbortController | null>(null);
  const externalSearchRequestRef = useRef<AbortController | null>(null);

  const loadSources = async () => {
    const res = await fetch(`/api/competitors/price-lists?format_code=${encodeURIComponent(formatCode)}`);
    const text = await res.text();
    const data = parseJsonOrNull(text);
    if (!res.ok) throw new Error(data?.detail || text || 'Не удалось загрузить прайс-листы конкурентов');
    setSources(Array.isArray(data) ? data.map((row: CompetitorSource) => ({
      ...row,
      sourceName: emitDisplayFallback(row.sourceKey, row.sourceName),
      branchName: emitDisplayFallback(row.sourceKey, row.branchName),
      competitorName: emitDisplayFallback(row.sourceKey, row.competitorName),
    })) : []);
  };

  const loadPercentiles = async () => {
    const res = await fetch(`/api/competitors/percentiles?format_code=${encodeURIComponent(formatCode)}&percentile_source=${encodeURIComponent(percentileSource)}&visibility=all`);
    const text = await res.text();
    const data = parseJsonOrNull(text);
    if (!res.ok) throw new Error(data?.detail || text || 'Не удалось загрузить персентили');
    setPercentiles(Array.isArray(data) ? data : []);
  };

  const loadPercentileRows = async () => {
    const params = new URLSearchParams({
      format_code: formatCode,
      percentile_source: percentileSource,
      region: percentileSource === 'emit' ? percentileRegion : '',
      competitor: percentileSource === 'emit' ? percentileCompetitor : '',
      source_key: percentileSource === 'emit' ? percentileSourceKey : '',
      api_identity: percentileSource === 'competitor' ? percentileApiIdentity : '',
      q: appliedPercentileSearch,
      percentile_filter: percentileFilter,
      competitor_filter: percentileCompetitorFilter,
      sort: percentileSort,
      direction: percentileDirection,
      page: String(percentilePage),
      page_size: '100',
    });
    const res = await fetch(`/api/competitors/percentile-rows?${params.toString()}`);
    const text = await res.text();
    const data = parseJsonOrNull(text) as PercentilePayload | null;
    if (!res.ok) throw new Error((data as any)?.detail || text || 'Не удалось загрузить персентили');
    setPercentileRows(Array.isArray(data?.items) ? data.items : []);
    setPercentileSummary(data?.summary || {
      totalProducts: 0,
      productsWithPercentile: 0,
      productsWithoutPercentile: 0,
      productsWithCompetitors: 0,
      productsWithoutCompetitors: 0,
      coveragePercent: 0,
    });
    setPercentileTotal(Number(data?.total || 0));
    setPercentilePageCount(Number(data?.pageCount || 0));
    setPercentileGroups(Array.isArray(data?.groups) ? data.groups : []);
    setPercentilePriceColumns(Array.isArray(data?.priceColumns) ? data.priceColumns : []);
    setPercentileNumbers(Array.isArray(data?.percentiles) ? data.percentiles.map(Number) : [10, 20, 30, 40, 60]);
    if (data && 'selectedRegion' in data && data.selectedRegion !== percentileRegion) setPercentileRegion(data.selectedRegion || '');
    if (data && 'selectedCompetitor' in data && data.selectedCompetitor !== percentileCompetitor) setPercentileCompetitor(data.selectedCompetitor || '');
    if (data && 'selectedSourceKey' in data && (data.selectedSourceKey || '') !== percentileSourceKey) setPercentileSourceKey(data.selectedSourceKey || '');
    if (data && 'selectedApiIdentity' in data && (data.selectedApiIdentity || '') !== percentileApiIdentity) setPercentileApiIdentity(data.selectedApiIdentity || '');
    if (data?.page && data.page !== percentilePage) setPercentilePage(data.page);
  };

  const loadProvisorDiagnostics = async () => {
    const res = await fetch(`/api/competitors/provisor-diagnostics?format_code=${encodeURIComponent(formatCode)}`);
    const text = await res.text();
    const data = parseJsonOrNull(text);
    if (!res.ok) throw new Error(data?.detail || text || 'Не удалось загрузить диагностику Provisor');
    setProvisorDiagnostics(data);
  };

  const requestProvisorDiagnostics = async () => {
    setIsLoading(true);
    setError(null);
    try {
      await loadProvisorDiagnostics();
    } catch (e: any) {
      setError(e?.message || 'Не удалось загрузить диагностику Provisor');
    } finally {
      setIsLoading(false);
    }
  };

  const loadProvisorAccounts = async () => {
    const res = await fetch('/api/provisor/accounts');
    const text = await res.text();
    const data = parseJsonOrNull(text);
    if (!res.ok) throw new Error(data?.detail || text || 'Не удалось загрузить аккаунты Provisor');
    setProvisorAccounts(Array.isArray(data) ? data : []);
  };

  const loadParserDailyRun = async () => {
    const res = await fetch('/api/parser-daily-run/current');
    const text = await res.text();
    const data = parseJsonOrNull(text);
    if (!res.ok) throw new Error(data?.detail || text || 'Failed to load morning parser status');
    setParserDailyRun(data || null);
  };

  const runParserDailyPipeline = async () => {
    setIsLoading(true);
    setError(null);
    try {
      const res = await fetch('/api/parser-daily-run/run-now', { method: 'POST' });
      const text = await res.text();
      const data = parseJsonOrNull(text);
      if (!res.ok) throw new Error(data?.detail || text || 'Failed to start morning parser');
      setParserDailyRun(data);
      toast.success(data?.created ? 'Morning parser queued' : 'Today\'s morning parser already exists');
    } catch (e: any) {
      setError(e?.message || 'Failed to start morning parser');
    } finally {
      setIsLoading(false);
    }
  };

  const setMorningAccount = async (accountId: number, enabled: boolean) => {
    const res = await fetch(`/api/price-source-accounts/${accountId}/morning-pipeline`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled }),
    });
    const text = await res.text();
    const data = parseJsonOrNull(text);
    if (!res.ok) throw new Error(data?.detail || text || 'Failed to update morning account');
    await loadProvisorAccounts();
  };

  const loadCodeMappings = async (signal?: AbortSignal) => {
    const params = new URLSearchParams({
      platform: mappingPlatform,
      status: mappingStatus,
      page: String(mappingPage),
      limit: '50',
      include_candidates: 'false',
      assortment: mappingAssortment,
      include_legacy_stock: 'true',
    });
    if (mappingBranch === '__all__') params.set('all_branches', 'true');
    else params.set('branch_id', mappingBranch);
    if (currentUser.role === 'admin') {
      params.set('task_scope', taskScope);
      if (taskScope.startsWith('user:')) {
        params.set('task_scope', 'user');
        params.set('assignee_user_id', taskScope.slice(5));
      }
    }
    if (mappingFormatScope === 'current') params.set('format_code', formatCode);
    const combinedQuery = [appliedProductQuery, appliedSourceQuery].filter(Boolean).join(' ').trim();
    if (combinedQuery) params.set('q', combinedQuery);
    const requestKey = params.toString();
    if (mappingRequestRef.current && mappingRequestKeyRef.current === requestKey) return;
    const controller = signal ? null : new AbortController();
    if (controller) {
      mappingRequestRef.current?.abort();
      mappingRequestRef.current = controller;
    }
    mappingRequestKeyRef.current = requestKey;
    const requestSignal = signal || controller?.signal;
    try {
      const res = await fetch(`/api/competitors/code-mappings/product-catalog?${params.toString()}`, { signal: requestSignal });
      const text = await res.text();
      const data = parseJsonOrNull(text);
      if (!res.ok) throw new Error(data?.detail || text || 'Не удалось загрузить таблицу соответствий');
      setCodeRows(Array.isArray(data?.items) ? data.items : []);
      setMetrics(Array.isArray(data?.metrics) ? data.metrics : []);
      setSourceCoverage(Array.isArray(data?.sourceCoverage) ? data.sourceCoverage : []);
      setStockScope(data?.stockScope || null);
      setAmbiguousProvisorProductCount(Number(data?.ambiguousProvisorProductCount || 0));
      setMappingPagination(data?.pagination || { page: mappingPage, pageSize: 50, total: 0, pageCount: 0 });
      setTaskCounts(data?.taskCounts || null);
      if (data?.pagination?.page && data.pagination.page !== mappingPage) setMappingPage(data.pagination.page);
    } finally {
      if (controller && mappingRequestRef.current === controller) mappingRequestRef.current = null;
      if (mappingRequestKeyRef.current === requestKey) mappingRequestKeyRef.current = '';
    }
  };

  const exportCodeMappings = async () => {
    setIsExportingMappings(true);
    setError(null);
    try {
      const res = await fetch('/api/competitors/code-mappings/export.xlsx');
      if (!res.ok) {
        const text = await res.text();
        const data = parseJsonOrNull(text);
        throw new Error(data?.detail || text || 'Не удалось выгрузить таблицу соответствия');
      }
      const blob = await res.blob();
      const disposition = res.headers.get('Content-Disposition') || '';
      const match = disposition.match(/filename\*=UTF-8''([^;]+)/);
      const filename = match ? decodeURIComponent(match[1]) : 'SAP_Provisor_mappings.xlsx';
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = filename;
      document.body.appendChild(link);
      link.click();
      link.remove();
      URL.revokeObjectURL(url);
      toast.success('Таблица соответствия выгружена');
    } catch (e: any) {
      const message = e?.message || 'Не удалось выгрузить таблицу соответствия';
      setError(message);
      toast.error(message);
    } finally {
      setIsExportingMappings(false);
    }
  };

  const loadPriceListTab = async () => {
    setIsLoading(true);
    setError(null);
    try {
      await Promise.all([loadSources(), loadProvisorAccounts(), loadParserDailyRun()]);
    } catch (e: any) {
      setError(e?.message || 'Ошибка загрузки');
    } finally {
      setIsLoading(false);
    }
  };

  useEffect(() => {
    setPercentileRegion('');
    setPercentileCompetitor('');
    setPercentileSourceKey('');
    setPercentileApiIdentity('');
    setPercentilePage(1);
    setPercentileRows([]);
    setPercentilePriceColumns([]);
  }, [formatCode, percentileSource]);

  useEffect(() => {
    if (activeTab !== 'price-lists') return;
    void loadPriceListTab();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [formatCode, activeTab]);

  useEffect(() => {
    if (activeTab !== 'price-lists') return;
    const timer = window.setInterval(() => { void loadParserDailyRun(); }, 10000);
    return () => window.clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeTab]);

  useEffect(() => {
    const timer = window.setTimeout(() => {
      setAppliedPercentileSearch(percentileSearch.trim());
      setPercentilePage(1);
    }, 250);
    return () => window.clearTimeout(timer);
  }, [percentileSearch]);

  useEffect(() => {
    if (activeTab !== 'percentiles') return;
    setIsLoading(true);
    void loadPercentileRows()
      .catch((e: any) => setError(e?.message || 'Не удалось загрузить персентили'))
      .finally(() => setIsLoading(false));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeTab, formatCode, percentileSource, percentileRegion, percentileCompetitor, percentileSourceKey, percentileApiIdentity, appliedPercentileSearch, percentileFilter, percentileCompetitorFilter, percentileSort, percentileDirection, percentilePage]);

  useEffect(() => {
    if (activeTab !== 'mappings') return;
    mappingRequestRef.current?.abort();
    const controller = new AbortController();
    mappingRequestRef.current = controller;
    const timer = window.setTimeout(() => {
      setIsLoading(true);
      void loadCodeMappings(controller.signal)
        .catch((e: any) => {
          if (e?.name !== 'AbortError') {
            setCodeRows([]);
            setMappingPagination({ page: mappingPage, pageSize: 50, total: 0, pageCount: 0 });
            setError(e?.message || 'Mapping table load failed');
          }
        })
        .finally(() => {
          if (mappingRequestRef.current === controller) {
            setIsLoading(false);
            mappingRequestRef.current = null;
          }
        });
    }, 250);
    return () => {
      window.clearTimeout(timer);
      mappingRequestRef.current?.abort();
      mappingRequestKeyRef.current = '';
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeTab, mappingPlatform, mappingStatus, mappingFormatScope, mappingAssortment, mappingBranch, appliedSourceQuery, appliedProductQuery, mappingPage, formatCode, taskScope]);

  useEffect(() => {
    void fetch('/api/references/branches')
      .then((response) => response.ok ? response.json() : [])
      .then((data) => setMappingBranches(Array.isArray(data) ? data : []));
  }, []);

  useEffect(() => {
    setMappingBranch(branch || '__all__');
    setMappingPage(1);
    setSelectedRow(null);
  }, [branch]);

  useEffect(() => {
    if (currentUser.role !== 'admin') return;
    void fetch('/api/manual-matching/workers')
      .then((response) => response.ok ? response.json() : { workers: [] })
      .then((data) => setMatchingWorkers(Array.isArray(data?.workers) ? data.workers : []));
  }, [currentUser.role]);

  useEffect(() => () => {
    candidateRequestRef.current?.abort();
    externalSearchRequestRef.current?.abort();
  }, []);

  const submitMappingSearch = () => {
    setAppliedSourceQuery(sourceQuery.trim());
    setAppliedProductQuery(productQuery.trim());
    setMappingPage(1);
  };

  const exportPercentiles = (fmt: 'csv' | 'xlsx') => {
    const params = new URLSearchParams({
      format_code: formatCode,
      percentile_source: percentileSource,
      region: percentileSource === 'emit' ? percentileRegion : '',
      competitor: percentileSource === 'emit' ? percentileCompetitor : '',
      source_key: percentileSource === 'emit' ? percentileSourceKey : '',
      api_identity: percentileSource === 'competitor' ? percentileApiIdentity : '',
      q: appliedPercentileSearch,
      percentile_filter: percentileFilter,
      competitor_filter: percentileCompetitorFilter,
      sort: percentileSort,
      direction: percentileDirection,
    });
    window.location.href = `/api/competitors/percentile-rows/export.${fmt}?${params.toString()}`;
  };

  const pollJob = async (jobId: string) => {
    while (true) {
      const res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}`);
      const text = await res.text();
      const data = parseJsonOrNull(text);
      if (!res.ok) throw new Error(data?.detail || text || 'Не удалось получить статус задачи');
      setActiveJob(data);
      if (data?.status === 'success') return data;
      if (['error', 'failed', 'cancelled', 'partial_success', 'interrupted'].includes(data?.status)) {
        throw new Error(data?.error || data?.message || 'Задача завершилась с ошибкой');
      }
      await new Promise((resolve) => window.setTimeout(resolve, 1500));
    }
  };

  const refreshSources = async (source: Platform, options?: { accountIds?: number[]; filialIds?: number[] }) => {
    setIsLoading(true);
    setError(null);
    try {
      const accountIds = Array.from(new Set((options?.accountIds || []).map((id) => Number(id)).filter((id) => Number.isFinite(id))));
      const filialIds = Array.from(new Set((options?.filialIds || []).map((id) => Number(id)).filter((id) => Number.isFinite(id))));
      if (source === 'vidman') {
        setVidmanRefreshResult(null);
        setActiveJob({ id: 'vidman-stage-43', status: 'running', progress: 20, message: 'Обновляем Vidman' });
        const res = await fetch(`/api/price-formats/${encodeURIComponent(formatCode)}/vidman/refresh`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ accountIds }),
        });
        const text = await res.text();
        const data = parseJsonOrNull(text);
        if (!res.ok) throw new Error(data?.detail || text || 'Не удалось обновить Vidman');
        setVidmanRefreshResult(data);
        setActiveJob({ id: 'vidman-stage-43', status: data?.status || 'success', progress: 100, message: 'Vidman обновлен' });
        await loadPriceListTab();
        toast.success(`Vidman обновлен: опубликовано ${fmtNumber(data?.publishedPlks || 0)}`);
        return;
      }
      const res = await fetch(`/api/price-formats/${encodeURIComponent(formatCode)}/competitor-price-lists/refresh`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ source, sourceType: source, forceRefresh: true, accountIds, filialIds }),
      });
      const text = await res.text();
      const data = parseJsonOrNull(text);
      if (!res.ok) throw new Error(data?.detail || text || 'Не удалось обновить источники');
      if (!data?.job_id) throw new Error('Сервер не вернул идентификатор задачи');
      setActiveJob({ id: data.job_id, status: data.status || 'pending', progress: 0, message: data.message || 'Обновляем источники' });
      await pollJob(data.job_id);
      await loadPriceListTab();
      toast.success(`${platformLabel(source)} обновлен`);
    } catch (e: any) {
      setError(e?.message || 'Ошибка обновления');
    } finally {
      setIsLoading(false);
    }
  };

  const manualFormData = () => {
    if (!excelFile) {
      setError('Select an XLSX or CSV file');
      return null;
    }
    const fd = new FormData();
    fd.append('file', excelFile);
    fd.append('name', manualName);
    fd.append('competitor', manualCompetitor);
    fd.append('branch', manualBranch);
    return fd;
  };

  const previewManualPriceList = async () => {
    const fd = manualFormData();
    if (!fd) return;
    setIsLoading(true);
    setError(null);
    try {
      const res = await fetch(`/api/price-formats/${encodeURIComponent(formatCode)}/competitor-price-lists/manual/preview`, {
        method: 'POST',
        body: fd,
      });
      const text = await res.text();
      const data = parseJsonOrNull(text);
      if (!res.ok) throw new Error(data?.detail || text || 'preview failed');
      setManualReport(data);
    } catch (e: any) {
      setError(e?.message || 'preview failed');
    } finally {
      setIsLoading(false);
    }
  };

  const uploadManualPriceList = async () => {
    if (!excelFile) {
      setError('Выберите Excel-файл');
      return;
    }
    setIsLoading(true);
    setError(null);
    try {
      const fd = manualFormData();
      if (!fd) return;
      const url = manualTargetId
        ? `/api/competitor-price-lists/${manualTargetId}/manual/reimport`
        : `/api/price-formats/${encodeURIComponent(formatCode)}/competitor-price-lists/manual`;
      const res = await fetch(url, {
        method: 'POST',
        body: fd,
      });
      const text = await res.text();
      const data = parseJsonOrNull(text);
      if (!res.ok) throw new Error(data?.detail || text || 'Не удалось загрузить Excel');
      await loadSources();
      setManualReport(data);
      setManualTargetId(null);
      setExcelFile(null);
      toast.success('Прайс-лист конкурента загружен');
    } catch (e: any) {
      setError(e?.message || 'Ошибка загрузки Excel');
    } finally {
      setIsLoading(false);
    }
  };

  const startManualReimport = (row: CompetitorSource) => {
    setManualTargetId(row.id);
    setManualName(row.sourceName || row.name || '');
    setManualCompetitor(row.competitorName || '');
    setManualBranch(row.branchName || '');
    setManualReport(null);
    setManualDialogOpen(true);
  };

  const loadManualHistory = async (row: CompetitorSource) => {
    setIsLoading(true);
    setError(null);
    try {
      const res = await fetch(`/api/competitor-price-lists/${row.id}/manual/imports`);
      const text = await res.text();
      const data = parseJsonOrNull(text);
      if (!res.ok) throw new Error(data?.detail || text || 'history failed');
      setManualHistory(Array.isArray(data?.items) ? data.items : []);
      setManualDialogOpen(true);
    } catch (e: any) {
      setError(e?.message || 'history failed');
    } finally {
      setIsLoading(false);
    }
  };

  const deactivateManualSource = async (row: CompetitorSource) => {
    setIsLoading(true);
    setError(null);
    try {
      const res = await fetch(`/api/competitor-price-lists/${row.id}/manual/deactivate`, { method: 'POST' });
      const text = await res.text();
      const data = parseJsonOrNull(text);
      if (!res.ok) throw new Error(data?.detail || text || 'deactivate failed');
      await loadSources();
    } catch (e: any) {
      setError(e?.message || 'deactivate failed');
    } finally {
      setIsLoading(false);
    }
  };

  const deleteManualSource = async (row: CompetitorSource) => {
    if (!window.confirm('Delete manual PLK? Active assignments must be deactivated first.')) return;
    setIsLoading(true);
    setError(null);
    try {
      const res = await fetch(`/api/competitor-price-lists/${row.id}/manual`, { method: 'DELETE' });
      const text = await res.text();
      const data = parseJsonOrNull(text);
      if (!res.ok) throw new Error(data?.detail || text || 'delete failed');
      await loadSources();
    } catch (e: any) {
      setError(e?.message || 'delete failed');
    } finally {
      setIsLoading(false);
    }
  };

  const openPriceList = async (id: number) => {
    setIsLoading(true);
    setError(null);
    try {
      const res = await fetch(`/api/competitor-price-lists/${id}`);
      const text = await res.text();
      const data = parseJsonOrNull(text);
      if (!res.ok) throw new Error(data?.detail || text || 'Не удалось открыть прайс');
      setOpened(data);
      setActiveListId(id);
    } catch (e: any) {
      setError(e?.message || 'Ошибка открытия');
    } finally {
      setIsLoading(false);
    }
  };

  const searchProducts = async (queryOverride?: string) => {
    const query = (queryOverride ?? productSearch).trim();
    if (!query) return;
    const params = new URLSearchParams({ q: query, limit: '30' });
    const res = await fetch(`/api/products/search?${params.toString()}`);
    const text = await res.text();
    const data = parseJsonOrNull(text);
    if (!res.ok) throw new Error(data?.detail || text || 'Не удалось найти товары');
    setProductResults(Array.isArray(data) ? data : []);
  };

  const searchExternalCandidates = async (queryOverride?: string) => {
    const query = (queryOverride ?? externalCandidateSearch).trim();
    if (!query) {
      setExternalSearchState('idle');
      setExternalSearchMessage('');
      setExternalCandidateResults([]);
      return;
    }
    externalSearchRequestRef.current?.abort();
    const controller = new AbortController();
    externalSearchRequestRef.current = controller;
    let timedOut = false;
    const timeoutId = window.setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, 40000);
    const searchPlatformLabel = platformLabel(rowPlatformForMapping(selectedRow));
    setIsSearchingExternal(true);
    setExternalSearchState('idle');
    setExternalSearchMessage(`Ищем в ${searchPlatformLabel}...`);
    setExternalCandidateResults([]);
    const params = new URLSearchParams({
      platform: rowPlatformForMapping(selectedRow),
      q: query,
      limit: '30',
    });
    if (mappingFormatScope === 'current') params.set('format_code', formatCode);
    try {
      const res = await fetch(`/api/competitor-items/search?${params.toString()}`, { signal: controller.signal });
      const text = await res.text();
      const data = parseJsonOrNull(text);
      if (!res.ok) {
        setExternalSearchState('error');
        setExternalSearchMessage(data?.detail || text || 'Не удалось выполнить поиск в Provisor');
        return;
      }
      const rows = Array.isArray(data) ? data : [];
      setExternalCandidateResults(rows);
      setExternalSearchState(rows.length ? 'success' : 'empty');
      setExternalSearchMessage(rows.length ? `Найдено: ${rows.length}` : 'По вашему запросу товары не найдены');
    } catch (err: any) {
      if (err?.name === 'AbortError') {
        if (timedOut) {
          setExternalSearchState('timeout');
          setExternalSearchMessage('Поиск занял слишком много времени. Попробуйте уточнить запрос.');
        }
        return;
      }
      setExternalSearchState('error');
      setExternalSearchMessage(err?.message || 'Не удалось выполнить поиск в Provisor');
    } finally {
      window.clearTimeout(timeoutId);
      if (externalSearchRequestRef.current === controller) {
        externalSearchRequestRef.current = null;
        setIsSearchingExternal(false);
      }
    }
  };

  const openVidmanImport = (row?: CompetitorSource) => {
    setVidmanTarget(row || null);
    setVidmanFile(null);
    setVidmanReport(null);
    setVidmanHistory([]);
    setVidmanAllowIncomplete(false);
    setVidmanPreviewLoading(false);
    setVidmanImportLoading(false);
    setVidmanError(null);
    setVidmanDialogOpen(true);
  };

  const previewVidmanImport = async () => {
    if (!vidmanFile) {
      setVidmanError('Выберите файл XLSX или XLS.');
      return;
    }
    setVidmanPreviewLoading(true);
    setVidmanReport(null);
    setVidmanError(null);
    setError(null);
    try {
      const fd = new FormData();
      fd.append('file', vidmanFile);
      fd.append('branch', branch);
      const res = await fetch(`/api/price-formats/${encodeURIComponent(formatCode)}/vidman-file/preview`, { method: 'POST', body: fd });
      const text = await res.text();
      const data = parseJsonOrNull(text);
      if (!res.ok) throw new Error(backendErrorText(data, text, 'Не удалось выполнить предпросмотр файла Vidman.'));
      setVidmanReport(data);
    } catch (e: any) {
      setVidmanError(localizeVidmanMessage(e?.message || 'Не удалось выполнить предпросмотр файла Vidman.'));
    } finally {
      setVidmanPreviewLoading(false);
    }
  };

  const confirmVidmanImport = async () => {
    if (!vidmanFile || !vidmanReport?.confirmationToken) return;
    setIsLoading(true);
    setVidmanImportLoading(true);
    setVidmanError(null);
    setError(null);
    try {
      const fd = new FormData();
      fd.append('file', vidmanFile);
      fd.append('checksum', vidmanReport.confirmationToken);
      fd.append('allow_incomplete', String(vidmanAllowIncomplete));
      fd.append('branch', branch);
      const res = await fetch(`/api/price-formats/${encodeURIComponent(formatCode)}/vidman-file/confirm`, { method: 'POST', body: fd });
      const text = await res.text();
      const data = parseJsonOrNull(text);
      if (!res.ok) throw new Error(backendErrorText(data, text, 'Не удалось импортировать файл Vidman.'));
      setVidmanReport(data);
      setVidmanFile(null);
      await loadSources();
      toast.success('Файл Vidman импортирован');
    } catch (e: any) {
      setVidmanError(localizeVidmanMessage(e?.message || 'Не удалось импортировать файл Vidman.'));
    } finally {
      setVidmanImportLoading(false);
      setIsLoading(false);
    }
  };

  const loadVidmanHistory = async (row: CompetitorSource) => {
    openVidmanImport(row);
    setIsLoading(true);
    try {
      const res = await fetch(`/api/competitor-price-lists/${row.id}/vidman/manual/imports`);
      const text = await res.text();
      const data = parseJsonOrNull(text);
      if (!res.ok) throw new Error(data?.detail || text || 'Не удалось загрузить историю Vidman.');
      setVidmanHistory(Array.isArray(data?.items) ? data.items : []);
    } catch (e: any) {
      setVidmanError(localizeVidmanMessage(e?.message || 'Не удалось загрузить историю Vidman.'));
    } finally {
      setIsLoading(false);
    }
  };

  const openVidmanMultiSourceImport = async () => {
    openVidmanImport();
    try {
      const res = await fetch(`/api/price-formats/${encodeURIComponent(formatCode)}/vidman-file/imports`);
      const text = await res.text();
      const data = parseJsonOrNull(text);
      if (!res.ok) throw new Error(data?.detail || text || 'Не удалось загрузить историю импортов Vidman.');
      setVidmanHistory(Array.isArray(data?.items) ? data.items : []);
    } catch (e: any) {
      setVidmanError(localizeVidmanMessage(e?.message || 'Не удалось загрузить историю импортов Vidman.'));
    }
  };

  const setVidmanMode = async (row: CompetitorSource, updateMode: 'auto' | 'manual') => {
    setIsLoading(true);
    setError(null);
    try {
      const res = await fetch(`/api/competitor-price-lists/${row.id}/vidman/update-mode`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ updateMode }),
      });
      const text = await res.text();
      const data = parseJsonOrNull(text);
      if (!res.ok) throw new Error(data?.detail || text || 'Не удалось изменить режим обновления Vidman.');
      await loadSources();
      toast.success(updateMode === 'auto' ? 'Автообновление Vidman восстановлено' : 'Включён ручной режим');
    } catch (e: any) {
      setError(localizeVidmanMessage(e?.message || 'Не удалось изменить режим обновления Vidman.'));
    } finally {
      setIsLoading(false);
    }
  };

  const loadCandidatesForRow = async (row: CodeMappingRow) => {
    if (row.candidates?.length || row.mappingStatus === 'mapped') return;
    const productId = Number(row.productId || row.ourProductId);
    if (!productId) return;
    candidateRequestRef.current?.abort();
    const controller = new AbortController();
    candidateRequestRef.current = controller;
    setIsLoadingCandidates(true);
    setSelectedCandidate(null);
    try {
      const res = await fetch(buildProductCatalogCandidateUrl(productId, rowPlatformForMapping(row), formatCode, mappingFormatScope === 'current'), { signal: controller.signal });
      const text = await res.text();
      const data = parseJsonOrNull(text);
      if (!res.ok) throw new Error(data?.detail || text || 'Не удалось загрузить кандидатов');
      const candidates = Array.isArray(data) ? data : [];
      const selectableCandidate = candidates.find((candidate: CodeMappingCandidate) => !candidate.mappingConflict && candidate.selectable !== false) || null;
      const fresh = {
        candidates,
        reviewCandidates: candidates,
        bestCandidate: selectableCandidate,
        candidatesCount: candidates.length,
        mappingStatus: candidates.length ? 'review' : row.mappingStatus,
        status: candidates.length ? 'review' : row.status,
      };
      setSelectedRow((current) => (Number(current?.productId) === productId ? { ...current, ...fresh } : current));
      setSelectedCandidate(selectableCandidate);
      setCodeRows((current) => current.map((item) => (Number(item.productId) === productId ? { ...item, ...fresh } : item)));
    } catch (err: any) {
      if (err?.name !== 'AbortError') throw err;
    } finally {
      if (candidateRequestRef.current === controller) {
        candidateRequestRef.current = null;
        setIsLoadingCandidates(false);
      }
    }
  };

  const selectMappingRow = (row: CodeMappingRow) => {
    candidateRequestRef.current?.abort();
    externalSearchRequestRef.current?.abort();
    setIsLoadingCandidates(false);
    setSelectedRow(row);
    setSelectedCandidate(row.bestCandidate || row.reviewCandidates?.[0] || row.candidates?.[0] || null);
    setSelectedProduct(null);
    const query = candidateQueryForRow(row);
    setProductSearch(query);
    setExternalCandidateSearch(query);
    setProductResults([]);
    setExternalCandidateResults([]);
    setExternalSearchState('idle');
    setExternalSearchMessage('');
    setIsSearchingExternal(false);
    void loadCandidatesForRow(row).catch((err: any) => setError(err?.message || 'Ошибка загрузки кандидатов'));
  };

  const mapSelected = async () => {
    const isProductCatalogSelection = isProductCatalogMappingRow(selectedRow);
    const productCatalogPayload =
      isProductCatalogSelection && selectedRow && selectedCandidate
        ? buildProductCatalogMappingPayload(selectedRow, selectedCandidate, rowPlatformForMapping(selectedRow))
        : null;
    const productId = productCatalogPayload ? productCatalogPayload.ourProductId : selectedProduct?.productId || selectedRow?.productId || selectedRow?.ourProductId;
    const candidate = selectedCandidate || selectedRow;
    if (!selectedRow || !productId || !candidate?.sourceMatchKey || (!productCatalogPayload && !selectedProduct)) {
      setError('Выберите наш товар и конкурентский товар-кандидат');
      return;
    }
    setIsLoading(true);
    setError(null);
    try {
      const mappingPayload =
        productCatalogPayload || {
          platform: candidate.platform === 'vidman' || candidate.platform === 'provisor' ? candidate.platform : rowPlatformForMapping(selectedRow),
          status: 'mapped',
          itemId: candidate.itemId,
          sourceExternalKey: candidate.sourceExternalKey,
          sourceMatchKey: candidate.sourceMatchKey,
          sourceName: candidate.sourceName,
          sourceManufacturer: candidate.sourceManufacturer,
          sourceDosageForm: candidate.sourceDosageForm,
          sourceNormalizedName: candidate.sourceNormalizedName,
          ourProductId: productId,
          confidence: candidate.confidence || 100,
        };
      const submit = async (transfer?: { transferFromProductId: number; goodsId: string }) => {
        const res = await fetch('/api/competitors/code-mappings', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(transfer ? {
            ...mappingPayload,
            sourceMatchKey: `provisor:${transfer.goodsId}`,
            transferFromProductId: transfer.transferFromProductId,
          } : mappingPayload),
        });
        const text = await res.text();
        return { res, text, detail: parseJsonOrNull(text)?.detail };
      };
      let result = await submit();
      const transfer = result.detail;
      if (result.res.status === 409 && currentUser.role === 'admin' &&
          Number.isInteger(transfer?.transferFromProductId)) {
        if (!window.confirm(`Перенести Goods ID ${transfer.goodsId} с SKU ${transfer.ownerSku} на SKU ${transfer.targetSku}?`)) return;
        result = await submit(transfer);
      }
      if (!result.res.ok) throw new Error(result.detail?.message || result.detail || result.text || 'Не удалось сохранить сопоставление');
      setSelectedRow(null);
      setSelectedCandidate(null);
      setSelectedProduct(null);
      setExternalCandidateResults([]);
      await loadCodeMappings();
      toast.success('Сопоставление сохранено');
    } catch (e: any) {
      setError(e?.message || 'Ошибка сопоставления');
    } finally {
      setIsLoading(false);
    }
  };

  const rejectRow = async (row: CodeMappingRow) => {
    const candidate = selectedCandidate || row.bestCandidate || row.reviewCandidates?.[0] || row.candidates?.[0] || row;
    setIsLoading(true);
    setError(null);
    try {
      const res = row.mappingId
        ? await fetch(`/api/competitors/code-mappings/${row.mappingId}/reject?task_product_id=${encodeURIComponent(String(row.productId || ''))}`, { method: 'POST' })
        : await fetch('/api/competitors/code-mappings', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              platform: candidate.platform || row.platform,
              status: 'rejected',
              productId: row.productId,
              itemId: candidate.itemId,
              sourceExternalKey: candidate.sourceExternalKey,
              sourceMatchKey: candidate.sourceMatchKey,
              sourceName: candidate.sourceName,
              sourceManufacturer: candidate.sourceManufacturer,
              sourceDosageForm: candidate.sourceDosageForm,
              sourceNormalizedName: candidate.sourceNormalizedName,
            }),
          });
      const text = await res.text();
      const data = parseJsonOrNull(text);
      if (!res.ok) throw new Error(data?.detail || text || 'Не удалось отклонить позицию');
      await loadCodeMappings();
      toast.success('Позиция отклонена');
    } catch (e: any) {
      setError(e?.message || 'Ошибка отклонения');
    } finally {
      setIsLoading(false);
    }
  };

  const unmapRow = async (row: CodeMappingRow) => {
    const mappingId = row.mappingId || row.mappings?.[0]?.mappingId || row.mappings?.[0]?.id;
    if (!mappingId) return;
    setIsLoading(true);
    setError(null);
    try {
      const res = await fetch(`/api/competitors/code-mappings/${mappingId}/unmap`, { method: 'POST' });
      const text = await res.text();
      const data = parseJsonOrNull(text);
      if (!res.ok) throw new Error(data?.detail || text || 'Не удалось отвязать позицию');
      await loadCodeMappings();
      toast.success('Сопоставление отвязано');
    } catch (e: any) {
      setError(e?.message || 'Ошибка отвязки');
    } finally {
      setIsLoading(false);
    }
  };

  const reassignSelectedTask = async (assignedUserId: number) => {
    if (!selectedRow?.productId) return;
    const res = await fetch(`/api/manual-matching/assignments/${selectedRow.productId}/reassign`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ assigned_user_id: assignedUserId }),
    });
    const data = parseJsonOrNull(await res.text());
    if (!res.ok) throw new Error(data?.detail || 'Не удалось переназначить задачу');
    setSelectedRow(null);
    await loadCodeMappings();
  };

  const reconcileMatchingTasks = async () => {
    const res = await fetch('/api/manual-matching/reconcile', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
    const data = parseJsonOrNull(await res.text());
    if (!res.ok) throw new Error(data?.detail || 'Не удалось распределить задачи');
    await loadCodeMappings();
    toast.success(`Назначено новых задач: ${data?.created || 0}`);
  };

  const filteredSources = useMemo(() => {
    const q = sourceSearch.trim().toLowerCase();
    return sources.filter((row) => {
      if (sourceFilter !== '__all__' && row.sourceType !== sourceFilter) return false;
      return !q || [row.sourceName, row.branchName, row.competitorName, row.accountLogin, row.name].some((value) => String(value || '').toLowerCase().includes(q));
    });
  }, [sources, sourceFilter, sourceSearch]);

  const provisorAccountOptions = useMemo(() => {
    const refreshedCounts = new Map<number, number>();
    for (const row of sources) {
      if (row.sourceType !== 'provisor') continue;
      const id = Number(row.accountId);
      if (!Number.isFinite(id)) continue;
      refreshedCounts.set(id, (refreshedCounts.get(id) || 0) + 1);
    }
    return provisorAccounts
      .map((account) => {
        const apiCount = Number(account.price_list_count);
        return {
          id: account.id,
          label: account.login || `Account ${account.id}`,
          count: Number.isFinite(apiCount) ? apiCount : refreshedCounts.get(account.id) || 0,
          status: account.status || 'not_checked',
          lastSuccessAt: account.last_success_at || null,
        };
      })
      .sort((a, b) => a.label.localeCompare(b.label));
  }, [provisorAccounts, sources]);

  const filteredProvisorAccountOptions = useMemo(() => {
    const q = provisorAccountSearch.trim().toLowerCase();
    if (!q) return provisorAccountOptions;
    return provisorAccountOptions.filter((account) => account.label.toLowerCase().includes(q));
  }, [provisorAccountOptions, provisorAccountSearch]);

  const selectedProvisorAccountCount = useMemo(() => {
    const availableIds = new Set(provisorAccountOptions.map((account) => account.id));
    return selectedProvisorAccountIds.filter((id) => availableIds.has(id)).length;
  }, [provisorAccountOptions, selectedProvisorAccountIds]);

  useEffect(() => {
    // Temporary selector diagnostics while Provisor account filtering is being stabilized.
    console.debug('[CompetitorsTab] Provisor account selector', {
      sourceRows: sources.length,
      provisorAccounts: provisorAccounts.length,
      provisorAccountOptions: provisorAccountOptions.length,
      selectedProvisorAccountIds: selectedProvisorAccountIds.length,
      filteredProvisorAccountOptions: filteredProvisorAccountOptions.length,
    });
  }, [filteredProvisorAccountOptions.length, provisorAccountOptions.length, provisorAccounts.length, selectedProvisorAccountIds.length, sources.length]);

  const sourceTypes = useMemo(() => Array.from(new Set(sources.map((row) => row.sourceType).filter(Boolean))).sort(), [sources]);
  const metricByPlatform = useMemo(() => Object.fromEntries(metrics.map((metric) => [metric.platform, metric])) as Record<Platform, CodeMappingMetric | undefined>, [metrics]);
  const selectedMetric = metricByPlatform[mappingPlatform];

  const toggleProvisorAccount = (accountId: number, checked: boolean) => {
    setSelectedProvisorAccountIds((prev) => (
      checked
        ? Array.from(new Set([...prev, accountId]))
        : prev.filter((id) => id !== accountId)
    ));
  };

  const renderProvisorAccountSelector = () => {
    if (!provisorAccountOptions.length) {
      return (
        <div className="mt-3 border-t border-gray-100 pt-3">
          <div className="rounded-md border border-dashed border-gray-200 px-3 py-2 text-sm text-gray-500">
            Аккаунты Provisor не найдены
            <span className="ml-2 text-xs text-gray-400">configured accounts: {provisorAccounts.length} · source rows: {sources.length}</span>
          </div>
        </div>
      );
    }

    return (
      <div className="mt-3 flex flex-col gap-2 border-t border-gray-100 pt-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <div className="text-sm font-medium text-gray-900">Аккаунты Provisor</div>
          <div className="text-xs text-gray-500">
            настроено: {provisorAccounts.length} · вариантов: {provisorAccountOptions.length} · выбрано ID: {selectedProvisorAccountIds.length} · отфильтровано: {filteredProvisorAccountOptions.length}
          </div>
        </div>
        <Popover open={provisorAccountSelectorOpen} onOpenChange={setProvisorAccountSelectorOpen}>
          <PopoverTrigger asChild>
            <button
              type="button"
              className="inline-flex h-9 w-full items-center justify-between gap-3 rounded-md border bg-background px-3 py-2 text-sm font-medium text-foreground transition-colors hover:bg-accent hover:text-accent-foreground focus-visible:outline-none focus-visible:ring-[3px] focus-visible:ring-ring/50 sm:w-[260px]"
            >
              <span className="truncate">Аккаунты ({selectedProvisorAccountCount} выбрано)</span>
              <ChevronDown className="h-4 w-4 shrink-0 text-gray-500" />
            </button>
          </PopoverTrigger>
          <PopoverContent align="end" className="z-[100] w-[min(calc(100vw-2rem),380px)] p-0">
            <div className="border-b border-gray-200 p-3">
              <div className="relative">
                <Search className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-gray-400" />
                <Input
                  value={provisorAccountSearch}
                  onChange={(e) => setProvisorAccountSearch(e.target.value)}
                  placeholder="Поиск по логину аккаунта"
                  className="h-9 pl-9"
                />
              </div>
              <div className="mt-3 flex items-center justify-between gap-2">
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  className="h-8 px-2"
                  onClick={() => setSelectedProvisorAccountIds(provisorAccountOptions.map((account) => account.id))}
                >
                  Выбрать все
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="h-8 px-2"
                  onClick={() => setSelectedProvisorAccountIds([])}
                >
                  Очистить
                </Button>
              </div>
            </div>
            <ScrollArea className="h-72">
              <div className="p-2">
                <div className="mb-2 rounded bg-gray-50 px-2 py-1 text-xs text-gray-500">
                  настроено: {provisorAccounts.length} · вариантов: {provisorAccountOptions.length} · выбрано ID: {selectedProvisorAccountIds.length} · отфильтровано: {filteredProvisorAccountOptions.length}
                </div>
                {filteredProvisorAccountOptions.map((account) => {
                  const checked = selectedProvisorAccountIds.includes(account.id);
                  const sourceAccount = provisorAccounts.find((item) => item.id === account.id);
                  return (
                    <label
                      key={account.id}
                      className="flex cursor-pointer items-center gap-3 rounded-md px-2 py-2 text-sm hover:bg-gray-50"
                    >
                      <Checkbox
                        checked={checked}
                        onCheckedChange={(value) => toggleProvisorAccount(account.id, value === true)}
                        aria-label={`Выбрать ${account.label}`}
                      />
                      <span className="min-w-0 flex-1 truncate text-gray-900">{account.label}</span>
                      <span className="shrink-0 tabular-nums text-gray-500">{account.count} ПЛК</span>
                      <span className="flex shrink-0 items-center gap-1 text-xs text-gray-600" onClick={(event) => event.stopPropagation()}>
                        <Checkbox
                          checked={Boolean(sourceAccount?.run_in_morning_pipeline)}
                          onCheckedChange={(value) => { void setMorningAccount(account.id, value === true).catch((e) => setError(e?.message || String(e))); }}
                          aria-label={`Morning pipeline ${account.label}`}
                          disabled={currentUser.role === 'viewer'}
                        />
                        morning
                      </span>
                    </label>
                  );
                })}
                {!filteredProvisorAccountOptions.length ? (
                  <div className="px-3 py-8 text-center text-sm text-gray-500">Аккаунты не найдены</div>
                ) : null}
              </div>
            </ScrollArea>
          </PopoverContent>
        </Popover>
      </div>
    );
  };

  const renderMappingsWorkflow = () => (
    <div className="space-y-4">
      <div className="admin-card flex flex-wrap items-center gap-4 p-4">
        <strong>{currentUser.role === 'admin' ? 'Задачи сопоставления' : 'Мои задачи'}</strong>
        <span>Осталось: {fmtNumber(currentUser.role === 'admin' ? taskCounts?.total_active : taskCounts?.my_active)}</span>
        <span className="font-medium text-red-700">Срочных: {fmtNumber(currentUser.role === 'admin' ? taskCounts?.totalUrgentActive : taskCounts?.myUrgentActive)}</span>
        <span>Завершено: {fmtNumber(currentUser.role === 'admin' ? taskCounts?.total_completed : taskCounts?.my_completed)}</span>
        {currentUser.role === 'admin' ? (
          <>
            <span>Не назначено: {fmtNumber(taskCounts?.unassigned_active)}</span>
            <Select value={taskScope} onValueChange={(value) => { setTaskScope(value); setMappingPage(1); setSelectedRow(null); }}>
              <SelectTrigger className="w-52"><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="all">Все</SelectItem>
                {matchingWorkers.map((worker) => <SelectItem key={worker.id} value={`user:${worker.id}`}>{worker.displayName}</SelectItem>)}
                <SelectItem value="unassigned">Не назначено</SelectItem>
              </SelectContent>
            </Select>
            {matchingWorkers.length === 2 ? (
              <Button size="sm" variant="outline" onClick={() => void reconcileMatchingTasks().catch((err) => setError(err?.message || 'Ошибка распределения'))}>
                Распределить новые задачи
              </Button>
            ) : null}
          </>
        ) : null}
      </div>
      <div className="admin-card p-4">
        <div className="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
          <div>
            <h3 className="text-base font-semibold text-gray-900">Таблица соответствий</h3>
            <p className="mt-1 text-sm text-gray-600">
              Сопоставления применяются глобально для площадки. Текущий контекст ЦФ: <strong>{formatCode}</strong>.
            </p>
          </div>
          <div className="grid grid-cols-2 gap-2 sm:flex">
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={isExportingMappings}
              onClick={() => void exportCodeMappings()}
            >
              <FileDown className={`mr-2 h-4 w-4 ${isExportingMappings ? 'animate-pulse' : ''}`} />
              {isExportingMappings ? 'Выгрузка...' : 'Скачать таблицу соответствия'}
            </Button>
            {[
              ['global', 'Все ЦФ / Global'],
              ['current', `ЦФ ${formatCode}`],
            ].map(([scope, label]) => (
              <Button
                key={scope}
                type="button"
                variant={mappingFormatScope === scope ? 'default' : 'outline'}
                size="sm"
                onClick={() => {
                  candidateRequestRef.current?.abort();
                  externalSearchRequestRef.current?.abort();
                  setIsLoadingCandidates(false);
                  setMappingFormatScope(scope as 'global' | 'current');
                  setMappingPage(1);
                  setSelectedRow(null);
                  setSelectedProduct(null);
                  setProductResults([]);
                  setSelectedCandidate(null);
                  setExternalCandidateResults([]);
                  setExternalSearchState('idle');
                  setExternalSearchMessage('');
                  setIsSearchingExternal(false);
                }}
              >
                {label}
              </Button>
            ))}
            {(['all', 'provisor', 'vidman'] as Platform[]).map((platform) => (
              <Button
                key={platform}
                type="button"
                variant={mappingPlatform === platform ? 'default' : 'outline'}
                size="sm"
                onClick={() => {
                  candidateRequestRef.current?.abort();
                  externalSearchRequestRef.current?.abort();
                  setIsLoadingCandidates(false);
                  setMappingPlatform(platform);
                  setMappingPage(1);
                  setSelectedRow(null);
                  setSelectedProduct(null);
                  setProductResults([]);
                  setSelectedCandidate(null);
                  setExternalCandidateResults([]);
                  setExternalSearchState('idle');
                  setExternalSearchMessage('');
                  setIsSearchingExternal(false);
                }}
              >
                {platformLabel(platform)}
              </Button>
            ))}
          </div>
        </div>
        <div className="mt-4 flex flex-wrap items-center gap-3 border-t border-gray-100 pt-4">
          <div className="flex flex-wrap gap-2" aria-label="Режим аналитики сопоставлений">
            {PRODUCT_CATALOG_ASSORTMENT_OPTIONS.map((option) => (
              <Button
                key={option.value}
                type="button"
                variant={mappingAssortment === option.value ? 'default' : 'outline'}
                size="sm"
                onClick={() => {
                  setMappingAssortment(option.value);
                  setMappingPage(1);
                  setSelectedRow(null);
                }}
              >
                {option.label}
              </Button>
            ))}
          </div>
          {mappingAssortment === 'active' ? (
            <span className="text-xs text-gray-500">Счётчики учитывают только товары с эффективным остатком больше нуля.</span>
          ) : (
            <span className="text-xs font-medium text-amber-700">Режим полного каталога: счётчики включают товары без остатка.</span>
          )}
          <Select
            value={mappingBranch}
            onValueChange={(value) => { setMappingBranch(value); setMappingPage(1); setSelectedRow(null); }}
            disabled={mappingFormatScope === 'current' && mappingAssortment === 'active'}
          >
            <SelectTrigger className="w-64"><SelectValue placeholder="Выберите филиал" /></SelectTrigger>
            <SelectContent>
              <SelectItem value="__all__">Все филиалы</SelectItem>
              {mappingBranches.map((item) => <SelectItem key={item.id} value={item.id}>{item.name}</SelectItem>)}
            </SelectContent>
          </Select>
          {mappingFormatScope === 'current' && mappingAssortment === 'active' ? (
            <span className="text-xs text-gray-500">Филиал определяется опорным филиалом ЦФ {formatCode}.</span>
          ) : null}
        </div>
        {stockScope ? (
          <div className="mt-3 rounded-md border border-blue-100 bg-blue-50 px-3 py-2 text-xs text-blue-900">
            <div>Остатки: {stockScope.scope === 'all_branches' ? 'все филиалы' : stockScope.branchId || 'филиал'} · снимков: {stockScope.activeSnapshots.length}</div>
            {stockScope.activeSnapshots.map((snapshot) => (
              <div key={`${snapshot.branchId}-${snapshot.snapshotId}`} className="mt-1">
                {snapshot.branchId}: {snapshot.sourceType || 'неизвестный источник'} · {snapshot.effectiveDate || 'дата не указана'}
                {snapshot.ageDays !== null && snapshot.ageDays !== undefined ? ` · ${snapshot.ageDays} дн.` : ''}
              </div>
            ))}
            {stockScope.legacyStockIncluded ? <div className="mt-1 font-semibold text-amber-800">Включены legacy-остатки без активного снимка: {stockScope.legacyBranches.join(', ')}</div> : null}
            {stockScope.carriedForwardProductCount > 0 ? <div className="mt-1 font-semibold text-amber-800">Перенесено из предыдущих снимков: {fmtNumber(stockScope.carriedForwardProductCount)} SKU</div> : null}
          </div>
        ) : null}
      </div>

      <div className="grid grid-cols-2 gap-3 lg:grid-cols-6">
        {[
          ['Всего наших SKU', selectedMetric?.total],
          ['Сопоставлено', selectedMetric?.mapped],
          ['Требуют проверки', selectedMetric?.review],
          ['Без сопоставления', selectedMetric?.unmapped],
          ['Покрытие сопоставлений', `${fmtNumber(selectedMetric?.mappingCoveragePercent ?? selectedMetric?.coveragePercent)}%`],
        ].map(([label, value]) => (
          <div key={String(label)} className="admin-card p-4">
            <div className="text-xs font-medium uppercase tracking-wide text-gray-500">{label}</div>
            <div className="mt-2 text-2xl font-semibold text-gray-900">{typeof value === 'string' ? value : fmtNumber(value as number | undefined)}</div>
          </div>
        ))}
      </div>

      <div className="grid grid-cols-1 gap-3 md:grid-cols-3">
        {sourceCoverage.map((item) => (
          <div key={item.platform} className="admin-card p-4">
            <div className="text-xs font-medium uppercase tracking-wide text-gray-500">Покрытие {platformLabel(item.platform)}</div>
            <div className="mt-2 text-xl font-semibold text-gray-900">{fmtNumber(item.coveragePercent)}%</div>
            <div className="mt-1 text-xs text-gray-500">{fmtNumber(item.mapped)} из {fmtNumber(item.total)} подтверждённых сопоставлений</div>
          </div>
        ))}
        <div className="admin-card p-4">
          <div className="text-xs font-medium uppercase tracking-wide text-gray-500">Неоднозначные Provisor ID</div>
          <div className="mt-2 text-xl font-semibold text-amber-700">{fmtNumber(ambiguousProvisorProductCount)}</div>
          <div className="mt-1 text-xs text-gray-500">Показываются отдельно и не означают наличие актуальной цены.</div>
        </div>
      </div>

      <div className="admin-card p-4">
        <div className="flex flex-col gap-3 xl:flex-row xl:items-center xl:justify-between">
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
            {(['all', 'mapped', 'review', 'unmapped'] as MappingStatus[]).map((status) => (
              <Button
                key={status}
                type="button"
                variant={mappingStatus === status ? 'default' : 'outline'}
                size="sm"
                onClick={() => {
                  candidateRequestRef.current?.abort();
                  externalSearchRequestRef.current?.abort();
                  setIsLoadingCandidates(false);
                  setMappingStatus(status);
                  setMappingPage(1);
                  setSelectedRow(null);
                  setSelectedProduct(null);
                  setProductResults([]);
                  setSelectedCandidate(null);
                  setExternalCandidateResults([]);
                  setExternalSearchState('idle');
                  setExternalSearchMessage('');
                  setIsSearchingExternal(false);
                }}
              >
                {statusLabel(status)}
              </Button>
            ))}
          </div>
          <div className="grid grid-cols-1 gap-2 lg:grid-cols-[minmax(220px,1fr)_minmax(220px,1fr)_auto]">
            <Input value={sourceQuery} onChange={(e) => setSourceQuery(e.target.value)} onKeyDown={(e) => { if (e.key === 'Enter') submitMappingSearch(); }} placeholder="Provisor product, goodsId, manufacturer" />
            <Input
              value={productQuery}
              onChange={(e) => setProductQuery(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter') submitMappingSearch(); }}
              placeholder="Наш SKU, товар или производитель"
            />
            <Button variant="outline" size="sm" onClick={submitMappingSearch}>
              <Search className="mr-2 h-4 w-4" />
              Найти
            </Button>
          </div>
        </div>
      </div>

      <div className="grid grid-cols-1 gap-4 xl:grid-cols-[minmax(420px,1fr)_minmax(360px,480px)]">
        <div className="admin-table-card">
          <div className="border-b border-gray-200 px-4 py-3">
            <div className="text-sm font-semibold text-gray-900">{statusLabel(mappingStatus)}: {platformLabel(mappingPlatform)}</div>
            <div className="text-xs text-gray-500">Выберите наш товар, затем подтвердите внешний кандидат или найдите товар вручную.</div>
          </div>
          <div className="thin-scrollbar max-h-[680px] overflow-auto">
            <table className="admin-table">
              <thead className="sticky top-0 z-10">
                <tr>
                  <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Наш SKU</th>
                  <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Наш товар</th>
                  <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Производитель</th>
                  <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Внешние сопоставления</th>
                  <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Счетчик</th>
                  <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Статус</th>
                </tr>
              </thead>
              <tbody>
                {codeRows.map((row) => (
                  <tr
                    key={`product-${row.productId}`}
                    className={`cursor-pointer ${Number(selectedRow?.productId) === Number(row.productId) ? 'bg-blue-50' : row.isStockPriority ? 'bg-amber-50/60' : ''}`}
                    onClick={() => selectMappingRow(row)}
                  >
                    <td className="px-4 py-3 text-sm text-gray-900">
                      <div className="font-medium">{row.sku || row.ourSku || '-'}</div>
                      <div className="mt-1 text-xs text-gray-500">ID {row.productId}</div>
                    </td>
                    <td className="px-4 py-3 text-sm text-gray-900 min-w-72">
                      <div>{row.name || row.ourName || '-'}</div>
                      {row.isStockPriority ? (
                        <div className="mt-1 flex flex-wrap items-center gap-2 text-xs">
                          <span className="rounded-full bg-red-100 px-2 py-0.5 font-semibold text-red-700">В ОСТАТКАХ</span>
                          <span className="font-medium text-red-700">Срочно сопоставить</span>
                          <span className="text-gray-600">В остатках: {fmtNumber(row.stockRegionCount)} рег.</span>
                          <span className="text-gray-600">Остаток: {fmtNumber(row.currentStockQty)}</span>
                        </div>
                      ) : null}
                    </td>
                    <td className="px-4 py-3 text-sm text-gray-700">{row.manufacturer || row.ourManufacturer || '-'}</td>
                    <td className="px-4 py-3 text-sm font-medium text-gray-900">{mappingSummary(row)}</td>
                    <td className="px-4 py-3 text-sm text-gray-700">{fmtNumber(row.mappingCount)} внешних ID</td>
                    <td className="px-4 py-3 text-sm">
                      <span className={`status-pill ${catalogStatusClass(row)}`}>{catalogStatusLabel(row)}</span>
                    </td>
                  </tr>
                ))}
                {!codeRows.length ? (
                  <tr>
                    <td colSpan={6} className="px-4 py-8 text-center text-sm text-gray-500">
                      Нет товаров по выбранным фильтрам
                    </td>
                  </tr>
                ) : null}
              </tbody>
            </table>
          </div>
          <div className="flex items-center justify-between gap-3 border-t border-gray-200 px-4 py-3 text-sm text-gray-600">
            <span>{fmtNumber(mappingPagination.total)} товаров - страница {fmtNumber(mappingPagination.page)} из {fmtNumber(mappingPagination.pageCount || 1)}</span>
            <div className="flex gap-2">
              <Button variant="outline" size="sm" disabled={mappingPage <= 1} onClick={() => setMappingPage((page) => Math.max(1, page - 1))}>Назад</Button>
              <Button variant="outline" size="sm" disabled={mappingPagination.pageCount === 0 || mappingPage >= mappingPagination.pageCount} onClick={() => setMappingPage((page) => page + 1)}>Вперед</Button>
            </div>
          </div>
        </div>

        <div className="admin-card p-4">
          {selectedRow ? (
            <div className="space-y-4">
              {currentUser.role === 'admin' && selectedRow.assignmentStatus === 'active' ? (
                <div className="flex flex-wrap gap-2">
                  {matchingWorkers.map((worker) => (
                    <Button key={worker.id} size="sm" variant="outline"
                      disabled={selectedRow.assignedUserId === worker.id}
                      onClick={() => void reassignSelectedTask(worker.id).catch((err) => setError(err?.message || 'Ошибка переназначения'))}>
                      Назначить: {worker.displayName}
                    </Button>
                  ))}
                </div>
              ) : null}
              <div>
                <div className="rounded-md border border-blue-200 bg-blue-50 p-3">
                  <div className="text-xs font-semibold uppercase tracking-wide text-blue-800">НАШ ТОВАР</div>
                  <div className="mt-2 text-sm text-blue-950">SKU: <span className="font-semibold">{selectedRow.sku || selectedRow.ourSku || '-'}</span></div>
                  <h3 className="mt-1 text-base font-semibold text-gray-900">{selectedRow.name || selectedRow.ourName || '-'}</h3>
                </div>
              </div>

              <div>
                <div className="mb-2 text-sm font-semibold text-gray-900">Кандидаты {platformLabel(rowPlatformForMapping(selectedRow))}</div>
                <div className="thin-scrollbar max-h-64 overflow-auto rounded-md border border-gray-200">
                  {isLoadingCandidates ? (
                    <div className="px-3 py-6 text-sm text-gray-600">
                      <div className="h-1 w-full overflow-hidden rounded bg-blue-100">
                        <div className="h-full w-1/2 animate-pulse rounded bg-blue-500" />
                      </div>
                      <div className="mt-3 font-medium text-gray-900">Ищем подходящие товары в {platformLabel(rowPlatformForMapping(selectedRow))}...</div>
                      <div className="mt-1 text-xs text-gray-500">Сравниваем название, форму, дозировку и другие характеристики</div>
                    </div>
                  ) : selectedRow.candidates?.length ? selectedRow.candidates.map((row) => (
                    <button
                      key={`${row.ourProductId || row.productId}-${row.sourceMatchKey}`}
                      type="button"
                      disabled={row.mappingConflict || row.selectable === false}
                      onClick={() => {
                        setSelectedCandidate(row);
                      }}
                      className={`block w-full border-b border-gray-100 px-3 py-2 text-left text-sm hover:bg-gray-50 disabled:cursor-not-allowed disabled:bg-red-50 ${selectedCandidate?.sourceMatchKey === row.sourceMatchKey ? 'bg-blue-50' : ''}`}
                    >
                      <div className="flex items-start justify-between gap-3">
                        <div className="min-w-0">
                          <div className="flex flex-wrap items-center gap-2 text-xs font-semibold uppercase tracking-wide text-gray-600">
                            <span>{sourcePlatformLabel(row.platform)}</span>
                            <span className="font-medium normal-case tracking-normal text-gray-500">goodsId: {row.sourceExternalKey || row.sourceMatchKey || '-'}</span>
                            {row.candidateSource === 'local_fallback' ? <span className="status-pill normal-case">локальный резервный поиск</span> : null}
                          </div>
                          <div className="mt-1 font-semibold text-gray-900">{row.sourceName || '-'}</div>
                          {row.dose || row.dosageForm || row.packageCount ? (
                            <div className="mt-1 text-xs text-gray-600">
                              {[row.dosageForm, row.dose, row.packageCount ? `№${row.packageCount}` : ''].filter(Boolean).join(' · ')}
                            </div>
                          ) : null}
                        </div>
                        <span className="shrink-0 text-xs text-gray-500">Уверенность: {fmtNumber(row.confidence)}%</span>
                      </div>
                      <div className="mt-2 flex flex-wrap gap-2 text-xs">
                        <span className="status-pill">{row.matchLevel || row.matchType || 'candidate'}</span>
                        <span className="status-pill">
                          {row.matchLevel === 'exact' ? 'Точное совпадение' : 'Совпадение по характеристикам'}
                        </span>
                        {row.manufacturerMismatch ? (
                          <span className="status-pill border-yellow-300 bg-yellow-50 text-yellow-800">Производитель отличается</span>
                        ) : null}
                      </div>
                      {row.manufacturerMismatch ? (
                        <div className="mt-2 rounded-md border border-yellow-200 bg-yellow-50 px-2 py-1 text-xs text-yellow-900">
                          Provisor manufacturer: {row.sourceManufacturer || 'не указан'}<br />
                          Our manufacturer: {row.ourManufacturer || row.internalManufacturer || 'не указан'}
                        </div>
                      ) : (
                        <div className="mt-1 text-xs text-gray-500">Производитель: {row.sourceManufacturer || 'не указан'}</div>
                      )}
                      {row.mappingConflict ? (
                        <div className="mt-2 rounded-md border border-red-300 bg-red-50 px-2 py-1 text-xs text-red-900">
                          Этот goodsId уже сопоставлен: {row.mappedProductSku || `product ${row.mappedProductId || ''}`} {row.mappedProductName || ''}. Сначала разрешите конфликт отдельно.
                        </div>
                      ) : null}
                      {row.explanation?.length ? (
                        <div className="mt-2 grid gap-1 text-xs text-gray-600">
                          {row.explanation.map((item) => (
                            <div key={`${item.label}-${item.message}`} className={item.status === 'warning' ? 'text-yellow-800' : item.status === 'conflict' ? 'text-red-700' : 'text-green-700'}>
                              {item.label}: {item.message}
                            </div>
                          ))}
                        </div>
                      ) : null}
                    </button>
                  )) : (
                    <div className="px-3 py-6 text-center text-sm text-gray-500">
                      Подходящие совпадения автоматически не найдены.<br />
                      Используйте поиск по внешним источникам ниже.
                    </div>
                  )}
                </div>
                <Button className="mt-3 w-full bg-blue-600 hover:bg-blue-700" onClick={mapSelected} disabled={isLoadingCandidates || !canConfirmProductCatalogMapping(selectedRow, selectedCandidate, isLoading)}>
                  <Link2 className="mr-2 h-4 w-4" />
                  Подтвердить сопоставление
                </Button>
              </div>

              <div className="rounded-md border border-gray-200 p-3">
                <div className="mb-2 text-sm font-semibold text-gray-900">Найти товар в {platformLabel(rowPlatformForMapping(selectedRow))}</div>
                <div className="grid grid-cols-1 gap-2">
                  <Input
                    value={externalCandidateSearch}
                    onChange={(e) => setExternalCandidateSearch(e.target.value)}
                    placeholder="Provisor product, goodsId, manufacturer"
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' && !isSearchingExternal) void searchExternalCandidates();
                    }}
                  />
                  <Button variant="outline" size="sm" disabled={isSearchingExternal} onClick={() => searchExternalCandidates()}>
                    <Search className="mr-2 h-4 w-4" />
                    {isSearchingExternal ? `Ищем в ${platformLabel(rowPlatformForMapping(selectedRow))}...` : `Найти товар в ${platformLabel(rowPlatformForMapping(selectedRow))}`}
                  </Button>
                </div>
                {isSearchingExternal ? (
                  <div className="mt-2 text-sm text-gray-600">
                    <div className="h-1 w-full overflow-hidden rounded bg-blue-100">
                      <div className="h-full w-1/2 animate-pulse rounded bg-blue-500" />
                    </div>
                    <div className="mt-2">Поиск по товарам {platformLabel(rowPlatformForMapping(selectedRow))}...</div>
                  </div>
                ) : externalSearchState !== 'idle' && externalSearchMessage ? (
                  <div className={`mt-2 text-sm ${externalSearchState === 'error' || externalSearchState === 'timeout' ? 'text-red-700' : 'text-gray-600'}`}>
                    {externalSearchMessage}
                  </div>
                ) : null}
                <Button className="mt-2 w-full" onClick={mapSelected} disabled={!canConfirmProductCatalogMapping(selectedRow, selectedCandidate, isLoading)}>
                  Сопоставить вручную
                </Button>
                {selectedCandidate ? (
                  <div className="mt-2 rounded-md bg-green-50 p-3 text-sm text-green-900">
                    <div className="font-semibold">Выбран кандидат {platformLabel(rowPlatformForMapping(selectedRow))}</div>
                    <div className="mt-1">goodsId: <strong>{selectedCandidate.sourceExternalKey || selectedCandidate.sourceMatchKey || '-'}</strong></div>
                    <div>{selectedCandidate.sourceName || '-'}</div>
                  </div>
                ) : null}
                {externalCandidateResults.length ? (
                  <div className="mt-3 max-h-56 overflow-auto rounded-md border border-gray-200">
                    {externalCandidateResults.map((row) => (
                      <button
                        key={`${row.platform}-${row.sourceMatchKey}`}
                        type="button"
                        disabled={row.mappingConflict || row.selectable === false}
                        onClick={() => setSelectedCandidate(row)}
                        className={`block w-full border-b border-gray-100 px-3 py-2 text-left text-sm hover:bg-gray-50 disabled:cursor-not-allowed disabled:bg-red-50 ${selectedCandidate?.sourceMatchKey === row.sourceMatchKey ? 'bg-blue-50' : ''}`}
                      >
                        <div className="flex flex-wrap items-center gap-2 text-xs font-semibold uppercase tracking-wide text-gray-600">
                          <span>{sourcePlatformLabel(row.platform)}</span>
                          <span className="font-medium normal-case tracking-normal text-gray-500">goodsId: {row.sourceExternalKey || row.sourceMatchKey || '-'}</span>
                          {row.candidateSource === 'local_fallback' ? <span className="status-pill normal-case">локальный резервный поиск</span> : null}
                        </div>
                        <div className="mt-1 font-medium text-gray-900">{row.sourceName || '-'}</div>
                        <div className="mt-1 text-xs text-gray-500">Производитель: {row.sourceManufacturer || 'не указан'}</div>
                        {row.mappingConflict ? (
                          <div className="mt-2 text-xs font-medium text-red-800">
                            Уже сопоставлен с {row.mappedProductSku || `product ${row.mappedProductId || ''}`} {row.mappedProductName || ''}
                          </div>
                        ) : null}
                      </button>
                    ))}
                  </div>
                ) : null}
              </div>

              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                <Button variant="outline" size="sm" onClick={() => rejectRow(selectedRow)} disabled={isLoading || selectedRow.status === 'rejected'}>
                  <XCircle className="mr-2 h-4 w-4" />
                  Отклонить
                </Button>
                <Button variant="outline" size="sm" className="text-red-600 hover:text-red-700" onClick={() => unmapRow(selectedRow)} disabled={!selectedRow.mappingId || selectedRow.status !== 'mapped' || isLoading}>
                  <Trash2 className="mr-2 h-4 w-4" />
                  Убрать сопоставление
                </Button>
              </div>

              <details className="rounded-md border border-gray-200 p-3 text-sm">
                <summary className="cursor-pointer font-medium text-gray-700">Технические детали</summary>
                <dl className="mt-3 grid grid-cols-1 gap-2 text-xs text-gray-600">
                  <div><dt className="font-medium text-gray-900">source_external_key</dt><dd>{selectedRow.sourceExternalKey || '-'}</dd></div>
                  <div><dt className="font-medium text-gray-900">source_match_key</dt><dd className="break-all">{selectedRow.sourceMatchKey || '-'}</dd></div>
                  <div><dt className="font-medium text-gray-900">match_type</dt><dd>{selectedRow.matchType || '-'}</dd></div>
                  <div><dt className="font-medium text-gray-900">item_id / mapping_id</dt><dd>{selectedRow.itemId} / {selectedRow.mappingId || '-'}</dd></div>
                </dl>
              </details>
            </div>
          ) : (
            <div className="flex min-h-[360px] items-center justify-center rounded-md border border-dashed border-gray-300 p-6 text-center">
              <div>
                <div className="text-base font-semibold text-gray-900">Выберите товар</div>
                <p className="mt-2 text-sm text-gray-600">После выбора здесь появятся кандидаты из внешних источников, ручной поиск и действия по сопоставлению.</p>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );

  return (
    <div className="space-y-4">
      {error ? <div className="rounded-md border border-red-200 bg-red-50 p-3 text-sm text-red-700">{error}</div> : null}
      <div className="admin-card p-4 text-sm">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <div className="font-medium text-gray-900">Morning parser pipeline</div>
            <div className="mt-1 flex flex-wrap gap-x-4 gap-y-1 text-gray-600">
              <span>Date: {parserDailyRun?.businessDate || '—'}</span>
              <span>Status: {parserDailyRun?.status || 'IDLE'}</span>
              <span>Emit: {parserDailyRun?.emitStatus || '—'} (attempt {parserDailyRun?.emitAttemptCount || 0})</span>
              <span>PLK: {parserDailyRun?.plkStatus || '—'}</span>
            </div>
            {parserDailyRun?.suspiciousReason ? <div className="mt-1 text-amber-700">{parserDailyRun.suspiciousReason}</div> : null}
            {parserDailyRun?.errorMessage ? <div className="mt-1 text-red-700">{parserDailyRun.errorMessage}</div> : null}
          </div>
          <Button variant="outline" size="sm" onClick={runParserDailyPipeline} disabled={isLoading || currentUser.role === 'viewer'}>
            <RefreshCw className={`mr-2 h-4 w-4 ${isLoading ? 'animate-spin' : ''}`} />
            Run morning pipeline
          </Button>
        </div>
      </div>
      {activeJob && ['pending', 'running'].includes(activeJob.status) ? (
        <div className="admin-card p-4">
          <div className="mb-2 flex items-center justify-between text-sm">
            <span className="font-medium text-gray-900">{activeJob.message || 'Выполняется задача'}</span>
            <span className="font-semibold text-blue-700">{activeJob.progress || 0}%</span>
          </div>
          <div className="h-2 overflow-hidden rounded-full bg-gray-100">
            <div className="h-full rounded-full bg-blue-600 transition-all" style={{ width: `${Math.max(0, Math.min(100, activeJob.progress || 0))}%` }} />
          </div>
        </div>
      ) : null}
      {activeJob?.result && !['pending', 'running'].includes(activeJob.status) ? (
        <div className="admin-card p-3 text-sm text-gray-700">
          <div className="flex flex-wrap gap-x-5 gap-y-1">
            <span><strong>Запрошено:</strong> {(activeJob.result.accounts_requested || []).join(', ') || 'все'}</span>
            <span><strong>Обработано:</strong> {(activeJob.result.accounts_processed || []).join(', ') || 'нет'}</span>
            <span><strong>Пропущено:</strong> {(activeJob.result.accounts_skipped || []).join(', ') || 'нет'}</span>
            <span><strong>Обновлено:</strong> {activeJob.result.updated_count || 0}</span>
            <span><strong>Без изменений:</strong> {activeJob.result.skipped_unchanged || 0}</span>
            <span><strong>Тайм-аут:</strong> {activeJob.result.skipped_timeout || 0}</span>
            <span><strong>Ошибки:</strong> {activeJob.result.progress?.failed || activeJob.result.error_count || 0}</span>
            <span><strong>Не запущено:</strong> {activeJob.result.progress?.unattempted || 0}</span>
          </div>
        </div>
      ) : null}

      <Tabs value={activeTab} onValueChange={(value) => setActiveTab(value as CompetitorsInternalTab)} className="w-full">
        <TabsList className="w-full justify-start border-b border-gray-200 rounded-none h-auto p-0 bg-transparent">
          <TabsTrigger value="price-lists" className="rounded-none border-b border-transparent data-[state=active]:border-blue-600 data-[state=active]:bg-transparent data-[state=active]:shadow-none data-[state=active]:text-blue-700 px-4 py-2">
            Прайс-листы конкурентов
          </TabsTrigger>
          <TabsTrigger value="percentiles" className="rounded-none border-b border-transparent data-[state=active]:border-blue-600 data-[state=active]:bg-transparent data-[state=active]:shadow-none data-[state=active]:text-blue-700 px-4 py-2">
            Персентили
          </TabsTrigger>
          <TabsTrigger value="mappings" className="rounded-none border-b border-transparent data-[state=active]:border-blue-600 data-[state=active]:bg-transparent data-[state=active]:shadow-none data-[state=active]:text-blue-700 px-4 py-2">
            Таблица соответствий
          </TabsTrigger>
        </TabsList>

        <TabsContent value="price-lists" className="m-0 pt-4">
          <div className="space-y-4">
            <div className="admin-card p-4">
              <div className="grid grid-cols-1 gap-3 lg:grid-cols-[180px_minmax(240px,1fr)_auto]">
                <Select value={sourceFilter} onValueChange={setSourceFilter}>
                  <SelectTrigger>
                    <SelectValue placeholder="Тип источника" />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="__all__">Все типы</SelectItem>
                    {sourceTypes.map((type) => (
                      <SelectItem key={type} value={type}>{type}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                <div className="relative">
                  <Search className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-gray-400" />
                  <Input value={sourceSearch} onChange={(e) => setSourceSearch(e.target.value)} placeholder="Поиск по региону, конкуренту, клиенту..." className="pl-10" />
                </div>
                <div className="flex flex-wrap gap-2">
                  <Button variant="outline" size="sm" onClick={() => refreshSources('provisor')} disabled={isLoading}>
                    <RefreshCw className={`mr-2 h-4 w-4 ${isLoading ? 'animate-spin' : ''}`} />
                    Обновить Provisor
                  </Button>
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => refreshSources('provisor', { accountIds: selectedProvisorAccountIds })}
                    disabled={isLoading || selectedProvisorAccountIds.length === 0}
                  >
                    <RefreshCw className={`mr-2 h-4 w-4 ${isLoading ? 'animate-spin' : ''}`} />
                    Обновить выбранные
                  </Button>
                  <Button variant="outline" size="sm" onClick={() => refreshSources('vidman')} disabled={isLoading}>
                    <RefreshCw className={`mr-2 h-4 w-4 ${isLoading ? 'animate-spin' : ''}`} />
                    Обновить Vidman
                  </Button>
                </div>
              </div>
              {renderProvisorAccountSelector()}
              {vidmanRefreshResult ? (
                <div className="mt-3 rounded border border-blue-100 bg-blue-50 px-3 py-2 text-sm text-blue-900">
                  <div className="flex flex-wrap gap-x-4 gap-y-1">
                    <span><strong>Vidman:</strong> {vidmanRefreshResult.status || 'success'}</span>
                    <span>PLK обработано: {fmtNumber(vidmanRefreshResult.processedPlks || 0)}</span>
                    <span>Опубликовано: {fmtNumber(vidmanRefreshResult.publishedPlks || 0)}</span>
                    <span>Сохранено прежних: {fmtNumber(vidmanRefreshResult.preservedPlks || 0)}</span>
                    <span>Ошибок: {fmtNumber(vidmanRefreshResult.failedPlks || 0)}</span>
                  </div>
                  {vidmanRefreshResult.results?.length ? (
                    <div className="mt-2 max-h-32 space-y-1 overflow-auto">
                      {vidmanRefreshResult.results.slice(0, 8).map((row) => (
                        <div key={`${row.main_id}-${row.name}`} className="flex flex-wrap gap-x-3 text-xs">
                          <span className="font-medium">{row.name || row.main_id}</span>
                          <span>{row.status || ''}</span>
                          <span>строк: {fmtNumber(row.rows_written || row.rows_to_publish || 0)}</span>
                          {row.skipped_reason ? <span>{row.skipped_reason}</span> : null}
                          {row.error ? <span>{row.error}</span> : null}
                        </div>
                      ))}
                    </div>
                  ) : null}
                </div>
              ) : null}
            </div>

            {provisorDiagnostics ? (
              <div className="admin-card p-4">
                <div className="flex flex-col gap-3 lg:flex-row lg:items-start lg:justify-between">
                  <div>
                    <h3 className="text-sm font-semibold text-gray-900">Диагностика Provisor</h3>
                    <p className="mt-1 text-sm text-gray-600">
                      ЦФ {provisorDiagnostics.formatCode}, филиал {provisorDiagnostics.branch || 'все филиалы'}
                    </p>
                  </div>
                  <Button variant="outline" size="sm" onClick={() => void requestProvisorDiagnostics()} disabled={isLoading}>
                    <RefreshCw className="mr-2 h-4 w-4" />
                    Обновить диагностику
                  </Button>
                </div>

                <div className="mt-4 grid grid-cols-2 gap-3 lg:grid-cols-7">
                  {[
                    ['Глобальные ПЛК Provisor', provisorDiagnostics.visibility.totalProvisorGlobalPool],
                    ['Видимы здесь', provisorDiagnostics.visibility.visibleForFormatBranch],
                    ['Скрыты по филиалу', provisorDiagnostics.visibility.hiddenByBranch],
                    ['Скрыты без строк', provisorDiagnostics.visibility.hiddenZeroItems],
                    ['Скрыты как дубликаты', provisorDiagnostics.visibility.hiddenByDedupe],
                    ['Выбрано', provisorDiagnostics.visibility.selectedTotal],
                    ['Активно', provisorDiagnostics.visibility.activeTotal],
                  ].map(([label, value]) => (
                    <div key={String(label)} className="rounded border border-gray-200 bg-white px-3 py-2">
                      <div className="text-xs font-medium uppercase text-gray-500">{label}</div>
                      <div className="mt-1 text-lg font-semibold tabular-nums text-gray-900">{fmtNumber(value as number)}</div>
                    </div>
                  ))}
                </div>

                <div className="mt-4 grid grid-cols-1 gap-4 xl:grid-cols-3">
                  <div className="rounded border border-gray-200 bg-white p-3">
                    <div className="text-xs font-medium uppercase text-gray-500">Покрытие</div>
                    <div className="mt-2 space-y-1 text-sm text-gray-700">
                      <div className="flex justify-between gap-3"><span>Всего товаров</span><strong>{fmtNumber(provisorDiagnostics.coverage.totalProducts)}</strong></div>
                      <div className="flex justify-between gap-3"><span>С goodsId</span><strong>{fmtNumber(provisorDiagnostics.coverage.productsWithProvisorGoodsId)}</strong></div>
                      <div className="flex justify-between gap-3"><span>Без goodsId</span><strong>{fmtNumber(provisorDiagnostics.coverage.productsWithoutProvisorGoodsId)}</strong></div>
                      <div className="flex justify-between gap-3"><span>Несопоставленные строки с goodsId</span><strong>{fmtNumber(provisorDiagnostics.coverage.unmatchedRowsWithGoodsId)}</strong></div>
                      <div className="flex justify-between gap-3"><span>Несопоставленные goodsId есть в товарах</span><strong>{fmtNumber(provisorDiagnostics.coverage.unmatchedRowsWhoseGoodsIdExistsInProduct)}</strong></div>
                    </div>
                  </div>

                  <div className="rounded border border-gray-200 bg-white p-3">
                    <div className="text-xs font-medium uppercase text-gray-500">Активные ПЛК Provisor</div>
                    <div className="mt-2 max-h-32 space-y-1 overflow-auto text-sm text-gray-700">
                      {provisorDiagnostics.coverage.activeProvisorPriceLists.length ? provisorDiagnostics.coverage.activeProvisorPriceLists.map((row) => (
                        <div key={row.id} className="flex justify-between gap-3">
                          <span className="truncate">{emitDisplayFallback(row.sourceKey, row.branchName || row.sourceKey)}</span>
                          <strong className="tabular-nums">{fmtNumber(row.itemsCount)}</strong>
                        </div>
                      )) : <span>Нет активных ПЛК Provisor</span>}
                    </div>
                  </div>

                  <div className="rounded border border-gray-200 bg-white p-3">
                    <div className="text-xs font-medium uppercase text-gray-500">Справочный филиал {provisorDiagnostics.referenceFilialCoverage.referenceFilialId}</div>
                    <div className="mt-2 space-y-1 text-sm text-gray-700">
                      <div className="flex justify-between gap-3"><span>Строк</span><strong>{fmtNumber(provisorDiagnostics.referenceFilialCoverage.rowsTotal)}</strong></div>
                      <div className="flex justify-between gap-3"><span>Строк с goodsId</span><strong>{fmtNumber(provisorDiagnostics.referenceFilialCoverage.rowsWithGoodsId)}</strong></div>
                      <div className="flex justify-between gap-3"><span>SKU сопоставлено</span><strong>{fmtNumber(provisorDiagnostics.referenceFilialCoverage.distributorGoodsIdMatchedProducts)}</strong></div>
                      <div className="flex justify-between gap-3"><span>SKU не найдено</span><strong>{fmtNumber(provisorDiagnostics.referenceFilialCoverage.skuNotFound)}</strong></div>
                    </div>
                  </div>
                </div>

                <div className="mt-4 grid grid-cols-1 gap-4 xl:grid-cols-2">
                  <div className="rounded border border-gray-200 bg-white p-3">
                    <div className="text-xs font-medium uppercase text-gray-500">Типы сопоставления</div>
                    <div className="mt-2 max-h-36 space-y-1 overflow-auto text-sm text-gray-700">
                      {provisorDiagnostics.coverage.matchTypeDistribution.map((row) => (
                        <div key={row.matchType} className="flex justify-between gap-3">
                          <span className="truncate">{row.matchType}</span>
                          <strong className="tabular-nums">{fmtNumber(row.rows)}</strong>
                        </div>
                      ))}
                    </div>
                  </div>

                  <div className="rounded border border-gray-200 bg-white p-3">
                    <div className="text-xs font-medium uppercase text-gray-500">Примеры ненайденных SKU</div>
                    <div className="mt-2 max-h-36 space-y-1 overflow-auto text-sm text-gray-700">
                      {provisorDiagnostics.referenceFilialCoverage.topSkuNotFoundExamples.length ? provisorDiagnostics.referenceFilialCoverage.topSkuNotFoundExamples.map((row, index) => (
                        <div key={`${row.sourceKey}-${row.distributorGoodsId}-${index}`} className="grid grid-cols-[120px_120px_minmax(0,1fr)] gap-2">
                          <span className="tabular-nums">{row.goodsId || 'нет goodsId'}</span>
                          <span className="truncate">{row.distributorGoodsId || 'нет SKU'}</span>
                          <span className="truncate">{row.name}</span>
                        </div>
                      )) : <span>Нет примеров</span>}
                    </div>
                  </div>
                </div>
              </div>
            ) : (
              <div className="admin-card p-4">
                <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                  <div>
                    <h3 className="text-sm font-semibold text-gray-900">Диагностика Provisor</h3>
                    <p className="mt-1 text-sm text-gray-600">Диагностика загружается по запросу.</p>
                  </div>
                  <Button variant="outline" size="sm" onClick={() => void requestProvisorDiagnostics()} disabled={isLoading}>
                    <RefreshCw className={`mr-2 h-4 w-4 ${isLoading ? 'animate-spin' : ''}`} />
                    Загрузить диагностику
                  </Button>
                </div>
              </div>
            )}

            <div className="admin-card p-4">
              <div className="grid grid-cols-1 gap-3 md:grid-cols-4">
                <Input placeholder="PLK name" value={manualName} onChange={(e) => setManualName(e.target.value)} />
                <Input placeholder="Competitor" value={manualCompetitor} onChange={(e) => setManualCompetitor(e.target.value)} />
                <Select value={manualBranch || '__none__'} onValueChange={(value) => setManualBranch(value === '__none__' ? '' : value)}>
                  <SelectTrigger><SelectValue placeholder="Branch / region" /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="__none__">Филиал ЦФ</SelectItem>
                    {historicalManualBranch ? (
                      <SelectItem value={historicalManualBranch}>{historicalManualBranch} (текущий исторический)</SelectItem>
                    ) : null}
                    {SUPPORTED_CITIES.map((city) => (
                      <SelectItem key={city} value={city}>{city}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                <Input type="file" accept=".xlsx,.csv" onChange={(e) => setExcelFile(e.target.files?.[0] ?? null)} />
              </div>
              <div className="mt-3 flex flex-wrap items-center gap-2">
                {manualTargetId ? <span className="status-pill warn">Reimport #{manualTargetId}</span> : <span className="status-pill ok">New manual PLK</span>}
                <Button variant="outline" size="sm" onClick={previewManualPriceList} disabled={isLoading}>
                  Preview
                </Button>
                <Button variant="outline" size="sm" onClick={uploadManualPriceList} disabled={isLoading}>
                  <FileUp className="mr-2 h-4 w-4" />
                  Загрузить ручной Excel
                </Button>
                <Button variant="outline" size="sm" onClick={() => void openVidmanMultiSourceImport()} disabled={isLoading}>
                  <FileUp className="mr-2 h-4 w-4" />
                  Загрузить Vidman-файл
                </Button>
              </div>
            </div>

              {manualTargetId ? (
                <Button variant="ghost" size="sm" onClick={() => { setManualTargetId(null); setManualReport(null); }} disabled={isLoading}>
                  Cancel reimport
                </Button>
              ) : null}
              {manualReport ? (
                <div className="mt-3 grid grid-cols-2 gap-2 text-sm md:grid-cols-6">
                  <div><span className="text-gray-500">Rows</span><div className="font-semibold tabular-nums">{fmtNumber(manualReport.totalRows)}</div></div>
                  <div><span className="text-gray-500">Valid</span><div className="font-semibold tabular-nums">{fmtNumber(manualReport.validRows)}</div></div>
                  <div><span className="text-gray-500">Invalid</span><div className="font-semibold tabular-nums">{fmtNumber(manualReport.invalidRows)}</div></div>
                  <div><span className="text-gray-500">Duplicates</span><div className="font-semibold tabular-nums">{fmtNumber(manualReport.duplicateRows)}</div></div>
                  <div><span className="text-gray-500">Matched</span><div className="font-semibold tabular-nums">{fmtNumber(manualReport.matchedRows)}</div></div>
                  <div><span className="text-gray-500">Status</span><div className="font-semibold">{manualReport.status || manualReport.mode || 'preview'}</div></div>
                </div>
              ) : null}

            <div className="admin-table-card">
              <div className="thin-scrollbar max-h-[560px] min-h-[360px] overflow-auto">
                <table className="admin-table">
                  <thead className="sticky top-0 z-10">
                    <tr>
                      <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Источник</th>
                      <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Регион / филиал</th>
                      <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Конкурент</th>
                      <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Клиент / логин</th>
                      <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Тип</th>
                      <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Филиал ЦФ</th>
                      <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Дата прайса</th>
                      <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Позиций</th>
                      <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Статус</th>
                      <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Статус проверки</th>
                      <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Последняя проверка</th>
                      <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Последняя замена данных</th>
                      <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Время источника</th>
                      <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Ошибки / timeout</th>
                      <th className="sticky-action-col px-4 py-3 text-right text-sm font-medium text-gray-700">Действия</th>
                    </tr>
                  </thead>
                  <tbody>
                    {filteredSources.map((row) => (
                      <tr key={row.id} className={activeListId === row.id ? 'bg-blue-50' : ''}>
                        <td className="px-4 py-3 text-sm font-medium text-gray-900 min-w-64">{emitDisplayFallback(row.sourceKey, row.sourceName || row.name)}</td>
                        <td className="px-4 py-3 text-sm text-gray-700 whitespace-nowrap">{row.branchName || 'Без филиала'}</td>
                        <td className="px-4 py-3 text-sm text-gray-700">{row.competitorName || '—'}</td>
                        <td className="px-4 py-3 text-sm text-gray-700 whitespace-nowrap">{row.accountLogin || row.accountId || '—'}</td>
                        <td className="px-4 py-3 text-sm text-gray-700">{row.sourceType}</td>
                        <td className="px-4 py-3 text-sm text-gray-700">
                          <span
                            className={`status-pill ${row.visibleForFormatBranch === false ? 'warn' : 'ok'}`}
                            title={row.branchMatchReason || row.branchMismatchReason || ''}
                          >
                            {row.visibleForFormatBranch === false ? 'Другой' : 'Совпадает'}
                          </span>
                        </td>
                        <td className="px-4 py-3 text-sm text-gray-700 whitespace-nowrap">{formatLocalDate(competitorPriceDate(row))}</td>
                        <td className="px-4 py-3 text-sm text-gray-700 tabular-nums">{fmtNumber(row.itemsCount)}</td>
                        <td className="px-4 py-3 text-sm text-gray-700">
                          <span className={`status-pill ${refreshStatusClass(row)}`} title={row.refreshMessage || row.status || ''}>
                            {refreshStatusLabel(row)}
                          </span>
                          {(row.sourceType === 'vidman' || row.sourceType === 'manual_vidman') && row.updateMode === 'manual' ? (
                            <span className="status-pill warn ml-1" title={row.latestManualFile || ''}>ручной</span>
                          ) : null}
                        </td>
                        <td className="px-4 py-3 text-sm text-gray-700"><span className={`status-pill ${competitorFreshnessClassName(row)}`}>{competitorFreshnessLabel(row)}</span></td>
                        <td className="px-4 py-3 text-sm text-gray-700 whitespace-nowrap">{formatLocalDateTime(competitorLastSuccessfulCheck(row))}</td>
                        <td className="px-4 py-3 text-sm text-gray-700 whitespace-nowrap">{formatLocalDateTime(competitorLastDataReplacement(row))}</td>
                        <td className="px-4 py-3 text-sm text-gray-700 whitespace-nowrap">{formatLocalDateTime(usefulSourceTimestamp(row))}</td>
                        <td className="px-4 py-3 text-sm text-gray-700">{row.errorSummary || row.refreshMessage || '—'}</td>
                        <td className="sticky-action-col px-4 py-3 text-sm">
                          <div className="flex items-center justify-end gap-2">
                            <Button variant="outline" size="sm" className="h-7 px-2" onClick={() => openPriceList(row.id)}>
                              <Eye className="mr-1 h-4 w-4" />
                              Открыть
                            </Button>
                            <Button variant="ghost" size="sm" className="h-7 px-2" onClick={() => { window.location.href = `/api/competitor-price-lists/${row.id}/export.csv`; }}>
                              CSV
                            </Button>
                            <Button variant="ghost" size="sm" className="h-7 px-2" onClick={() => { window.location.href = `/api/competitor-price-lists/${row.id}/export.xlsx`; }}>
                              XLSX
                            </Button>
                            {row.sourceType === 'provisor' || row.sourceType === 'vidman' ? (
                              <Button
                                variant="ghost"
                                size="sm"
                                className="h-7 px-2"
                                onClick={() => refreshSources(row.sourceType as Platform, {
                                  accountIds: row.accountId ? [Number(row.accountId)] : [],
                                  filialIds: row.sourceType === 'provisor' && row.filialId ? [Number(row.filialId)] : [],
                                })}
                                disabled={isLoading || (row.sourceType === 'vidman' && row.updateMode === 'manual')}
                              >
                                Пересчитать
                              </Button>
                            ) : null}
                            {row.sourceType === 'vidman' || row.sourceType === 'manual_vidman' ? (
                              <>
                                <Button variant="ghost" size="sm" className="h-7 px-2" onClick={() => loadVidmanHistory(row)} disabled={isLoading}>
                                  История
                                </Button>
                                {row.updateMode === 'manual' ? (
                                  <Button variant="ghost" size="sm" className="h-7 px-2" onClick={() => setVidmanMode(row, 'auto')} disabled={isLoading}>
                                    Вернуть автообновление
                                  </Button>
                                ) : null}
                              </>
                            ) : null}
                            {row.sourceType === 'manual' ? (
                              <>
                                <Button variant="ghost" size="sm" className="h-7 px-2" onClick={() => startManualReimport(row)} disabled={isLoading}>
                                  Reimport
                                </Button>
                                <Button variant="ghost" size="sm" className="h-7 px-2" onClick={() => loadManualHistory(row)} disabled={isLoading}>
                                  History
                                </Button>
                                <Button variant="ghost" size="sm" className="h-7 px-2" onClick={() => deactivateManualSource(row)} disabled={isLoading}>
                                  Deactivate
                                </Button>
                                <Button variant="ghost" size="sm" className="h-7 px-2 text-red-600" onClick={() => deleteManualSource(row)} disabled={isLoading}>
                                  <Trash2 className="h-4 w-4" />
                                </Button>
                              </>
                            ) : null}
                          </div>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>

            {opened ? (
              <div className="admin-card p-5 space-y-4">
                <div className="flex items-center justify-between gap-2">
                  <h3 className="text-sm font-semibold text-gray-900">Строки прайса: {opened.meta?.name}</h3>
                  <div className="flex gap-2">
                    <Button variant="outline" size="sm" onClick={() => { if (activeListId) window.location.href = `/api/competitor-price-lists/${activeListId}/export.xlsx`; }}>
                      <FileDown className="mr-2 h-4 w-4" />
                      Excel
                    </Button>
                    <Button variant="outline" size="sm" onClick={() => { if (activeListId) window.location.href = `/api/competitor-price-lists/${activeListId}/export.csv`; }}>
                      <FileDown className="mr-2 h-4 w-4" />
                      CSV
                    </Button>
                  </div>
                </div>
                <div className="admin-table-card">
                  <div className="thin-scrollbar max-h-[420px] overflow-auto">
                    <table className="admin-table">
                      <thead className="sticky top-0 z-10">
                        <tr>
                          <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">goodsId</th>
                          <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">distributorGoodsId</th>
                          <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Название</th>
                          <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Производитель</th>
                          <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Цена</th>
                          <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Остаток</th>
                          <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Тип сопоставления</th>
                        </tr>
                      </thead>
                      <tbody>
                        {opened.items.map((item, index) => (
                          <tr key={`${item.provisor_id}-${index}`}>
                            <td className="px-4 py-3 text-sm text-gray-700">{item.provisor_goods_id || '—'}</td>
                            <td className="px-4 py-3 text-sm text-gray-700">{item.distributor_goods_id || '—'}</td>
                            <td className="px-4 py-3 text-sm text-gray-900 min-w-80">{item.name || item.distributor_goods_name}</td>
                            <td className="px-4 py-3 text-sm text-gray-700">{item.manufacturer || '—'}</td>
                            <td className="px-4 py-3 text-sm text-gray-900 tabular-nums">{fmtNumber(item.distributor_price)}</td>
                            <td className="px-4 py-3 text-sm text-gray-700 tabular-nums">{fmtNumber(item.stock)}</td>
                            <td className="px-4 py-3 text-sm text-gray-700">{item.match_type || 'не сопоставлено'}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              </div>
            ) : null}
          </div>
        </TabsContent>

        <TabsContent value="percentiles" className="m-0 pt-4">
          {activeTab === 'percentiles' ? (
            <PercentileBrowser
              rows={percentileRows}
              summary={percentileSummary}
              total={percentileTotal}
              page={percentilePage}
              pageCount={percentilePageCount}
              groups={percentileGroups}
              percentileSource={percentileSource}
              selectedRegion={percentileRegion}
              selectedCompetitor={percentileCompetitor}
              selectedSourceKey={percentileSourceKey}
              selectedApiIdentity={percentileApiIdentity}
              priceColumns={percentilePriceColumns}
              percentileNumbers={percentileNumbers}
              search={percentileSearch}
              percentileFilter={percentileFilter}
              competitorFilter={percentileCompetitorFilter}
              sort={percentileSort}
              direction={percentileDirection}
              onSearch={setPercentileSearch}
              onPercentileFilter={(value) => { setPercentileFilter(value); setPercentilePage(1); }}
              onCompetitorFilter={(value) => { setPercentileCompetitorFilter(value); setPercentilePage(1); }}
              onPercentileSource={(value) => {
                setPercentileSource(value);
                setPercentileRegion('');
                setPercentileCompetitor('');
                setPercentileSourceKey('');
                setPercentileApiIdentity('');
                setPercentilePage(1);
              }}
              onSort={(value) => { setPercentileSort(value); setPercentilePage(1); }}
              onDirection={(value) => { setPercentileDirection(value); setPercentilePage(1); }}
              onRegion={(value) => { setPercentileRegion(value); setPercentileCompetitor(''); setPercentileSourceKey(''); setPercentileApiIdentity(''); setPercentilePage(1); }}
              onCompetitor={(value) => {
                if (percentileSource === 'competitor') {
                  const group = percentileGroups.find((item) => item.competitor === value);
                  setPercentileApiIdentity(group?.apiIdentity || '');
                  setPercentileSourceKey(group?.sourceKey || '');
                  setPercentileRegion('');
                  setPercentileCompetitor(group?.competitor || value);
                } else {
                  setPercentileCompetitor(value);
                }
                setPercentilePage(1);
              }}
              onSourceKey={(value) => {
                const group = percentileGroups.find((item) => (item.apiIdentity || item.sourceKey || item.id) === value);
                if (percentileSource === 'competitor') {
                  setPercentileApiIdentity(group?.apiIdentity || value);
                  setPercentileSourceKey(group?.sourceKey || '');
                } else {
                  setPercentileSourceKey(value);
                  setPercentileApiIdentity('');
                }
                setPercentileRegion(group?.region || '');
                setPercentileCompetitor(group?.competitor || '');
                setPercentilePage(1);
              }}
              onPage={setPercentilePage}
              onExport={exportPercentiles}
            />
          ) : null}
        </TabsContent>

        <TabsContent value="percentiles-legacy" className="m-0 pt-4">
          <div className="admin-table-card">
            <div className="overflow-x-auto">
              <table className="admin-table">
                <thead>
                  <tr>
                    <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Источник</th>
                    <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Регион</th>
                    <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Конкурент</th>
                    <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Персентиль</th>
                    <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">SKU</th>
                    <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Количество источников</th>
                    <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Дата расчета</th>
                  </tr>
                </thead>
                <tbody>
                  {percentiles.map((row) => (
                    <tr key={row.id}>
                      <td className="px-4 py-3 text-sm font-medium text-gray-900">{row.name}</td>
                      <td className="px-4 py-3 text-sm text-gray-700">{row.region}</td>
                      <td className="px-4 py-3 text-sm text-gray-700">{row.competitor}</td>
                      <td className="px-4 py-3 text-sm text-gray-900">P{row.percentile}</td>
                      <td className="px-4 py-3 text-sm text-gray-700 tabular-nums">{fmtNumber(row.skuCount)}</td>
                      <td className="px-4 py-3 text-sm text-gray-700 tabular-nums">{fmtNumber(row.sourceCount)}</td>
                      <td className="px-4 py-3 text-sm text-gray-700 whitespace-nowrap">{row.generatedAt || '—'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        </TabsContent>

        <TabsContent value="mappings" className="m-0 pt-4">
          {activeTab === 'mappings' ? renderMappingsWorkflow() : null}
          {false && (
          <div className="space-y-4">
            <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
              {(['provisor', 'vidman'] as Platform[]).map((platform) => {
                const metric = metricByPlatform[platform];
                return (
                  <button
                    key={platform}
                    type="button"
                    onClick={() => setMappingPlatform(platform)}
                    className={`admin-card p-4 text-left transition ${mappingPlatform === platform ? 'ring-2 ring-blue-500' : ''}`}
                  >
                    <div className="flex items-center justify-between">
                      <div className="text-sm font-semibold text-gray-900">{platformLabel(platform)}</div>
                      <div className="text-lg font-semibold text-blue-700">{fmtNumber(metric?.mappingCoveragePercent ?? metric?.coveragePercent)}%</div>
                    </div>
                    <div className="mt-3 grid grid-cols-4 gap-2 text-xs text-gray-600">
                      <span>Всего: <strong className="text-gray-900">{fmtNumber(metric?.total)}</strong></span>
                      <span>ОК: <strong className="text-gray-900">{fmtNumber(metric?.mapped)}</strong></span>
                      <span>Нет: <strong className="text-gray-900">{fmtNumber(metric?.unmapped)}</strong></span>
                      <span>Отклонено: <strong className="text-gray-900">{fmtNumber(metric?.rejected)}</strong></span>
                    </div>
                  </button>
                );
              })}
            </div>

            <div className="admin-card p-4">
              <div className="grid grid-cols-1 gap-3 xl:grid-cols-[160px_180px_minmax(220px,1fr)_minmax(220px,1fr)_auto]">
                <Select value={mappingPlatform} onValueChange={(value) => setMappingPlatform(value as Platform)}>
                  <SelectTrigger>
                    <SelectValue placeholder="Площадка" />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="provisor">Provisor</SelectItem>
                    <SelectItem value="vidman">Vidman</SelectItem>
                  </SelectContent>
                </Select>
                <Select value={mappingStatus} onValueChange={(value) => setMappingStatus(value as MappingStatus)}>
                  <SelectTrigger>
                    <SelectValue placeholder="Статус" />
                  </SelectTrigger>
                  <SelectContent>
                    {(['all', 'mapped', 'unmapped', 'rejected'] as MappingStatus[]).map((item) => (
                      <SelectItem key={item} value={item}>{statusLabel(item)}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                <Input value={sourceQuery} onChange={(e) => setSourceQuery(e.target.value)} placeholder="Поиск по товару конкурента" />
                <Input value={productQuery} onChange={(e) => setProductQuery(e.target.value)} placeholder="Поиск по нашему товару" />
                <Button variant="outline" size="sm" onClick={loadCodeMappings}>
                  <Search className="mr-2 h-4 w-4" />
                  Найти
                </Button>
              </div>
            </div>

            <div className="admin-card p-4">
              <div className="grid grid-cols-1 gap-3 lg:grid-cols-[minmax(260px,1fr)_auto]">
                <Input
                  value={productSearch}
                  onChange={(e) => setProductSearch(e.target.value)}
                  placeholder="Наш товар для сопоставления: SKU, название, производитель"
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') void searchProducts().catch((err: any) => setError(err?.message || 'Ошибка поиска'));
                  }}
                />
                <div className="flex gap-2">
                  <Button variant="outline" size="sm" onClick={() => searchProducts().catch((err: any) => setError(err?.message || 'Ошибка поиска'))}>
                    <Search className="mr-2 h-4 w-4" />
                    Найти товар
                  </Button>
                  <Button onClick={mapSelected} disabled={isLoading || !selectedRow || !selectedProduct} className="bg-blue-600 hover:bg-blue-700">
                    <Link2 className="mr-2 h-4 w-4" />
                    Сопоставить
                  </Button>
                </div>
              </div>
              {selectedRow ? (
                <div className="mt-3 rounded-md bg-blue-50 p-3 text-sm text-blue-900">
                  Выбрана позиция {platformLabel(selectedRow.platform)}: <strong>{selectedRow.sourceName}</strong>
                </div>
              ) : null}
              {selectedProduct ? (
                <div className="mt-2 rounded-md bg-green-50 p-3 text-sm text-green-900">
                  Выбран наш товар: <strong>{selectedProduct.sku}</strong> {selectedProduct.name}
                </div>
              ) : null}
              {productResults.length ? (
                <div className="mt-3 max-h-56 overflow-auto rounded-md border border-gray-200">
                  {productResults.map((row) => (
                    <button
                      key={`${row.productId}-${row.sku}`}
                      type="button"
                      onClick={() => setSelectedProduct(row)}
                      className={`block w-full border-b border-gray-100 px-3 py-2 text-left text-sm hover:bg-gray-50 ${selectedProduct?.productId === row.productId ? 'bg-blue-50' : ''}`}
                    >
                      <span className="font-medium text-gray-900">{row.sku}</span>
                      <span className="ml-2 text-gray-700">{row.name}</span>
                      <span className="ml-2 text-xs text-gray-500">{row.manufacturer}</span>
                    </button>
                  ))}
                </div>
              ) : null}
            </div>

            <div className="admin-table-card">
              <div className="thin-scrollbar max-h-[640px] overflow-auto">
                <table className="admin-table">
                  <thead className="sticky top-0 z-10">
                    <tr>
                      <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Статус</th>
                      <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Площадка</th>
                      <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">External key</th>
                      <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Товар конкурента</th>
                      <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Производитель конкурента</th>
                      <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Наш SKU</th>
                      <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Наш товар</th>
                      <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Источник</th>
                      <th className="px-4 py-3 text-left text-sm font-medium text-gray-700">Тип сопоставления</th>
                      <th className="sticky-action-col px-4 py-3 text-right text-sm font-medium text-gray-700">Действия</th>
                    </tr>
                  </thead>
                  <tbody>
                    {codeRows.map((row) => (
                      <tr key={`${row.platform}-${row.sourceMatchKey}-${row.itemId}`} className={selectedRow?.itemId === row.itemId ? 'bg-blue-50' : ''}>
                        <td className="px-4 py-3 text-sm text-gray-700">{statusLabel(row.status)}</td>
                        <td className="px-4 py-3 text-sm text-gray-700">{platformLabel(row.platform)}</td>
                        <td className="px-4 py-3 text-sm text-gray-700">{row.sourceExternalKey || '—'}</td>
                        <td className="px-4 py-3 text-sm text-gray-900 min-w-80">{row.sourceName || '—'}</td>
                        <td className="px-4 py-3 text-sm text-gray-700">{row.sourceManufacturer || '—'}</td>
                        <td className="px-4 py-3 text-sm font-medium text-gray-900">{row.ourSku || row.matchedSku || '—'}</td>
                        <td className="px-4 py-3 text-sm text-gray-900 min-w-80">{row.ourName || '—'}</td>
                        <td className="px-4 py-3 text-sm text-gray-700">{row.priceListName || '—'}</td>
                        <td className="px-4 py-3 text-sm text-gray-700">{row.matchType || '—'}</td>
                        <td className="sticky-action-col px-4 py-3 text-right text-sm">
                          <div className="flex items-center justify-end gap-2">
                            <Button variant="outline" size="sm" className="h-7 px-2" onClick={() => setSelectedRow(row)} disabled={row.status === 'rejected'}>
                              Выбрать
                            </Button>
                            <Button variant="ghost" size="sm" className="h-7 px-2" onClick={() => rejectRow(row)} disabled={isLoading || row.status === 'rejected'}>
                              <XCircle className="mr-1 h-4 w-4" />
                              Отклонить
                            </Button>
                            <Button variant="ghost" size="sm" className="h-7 px-2 text-red-600 hover:text-red-700" onClick={() => unmapRow(row)} disabled={!row.mappingId || row.status !== 'mapped' || isLoading}>
                              <Trash2 className="mr-1 h-4 w-4" />
                              Отвязать
                            </Button>
                          </div>
                        </td>
                      </tr>
                    ))}
                    {!codeRows.length ? (
                      <tr>
                        <td colSpan={10} className="px-4 py-8 text-center text-sm text-gray-500">
                          Нет позиций по выбранным фильтрам
                        </td>
                      </tr>
                    ) : null}
                  </tbody>
                </table>
              </div>
            </div>
          </div>
          )}
        </TabsContent>
      </Tabs>
      <Dialog open={vidmanDialogOpen} onOpenChange={setVidmanDialogOpen}>
        <DialogContent className="max-w-4xl">
          <DialogHeader>
            <DialogTitle>Импорт ПЛК из Vidman</DialogTitle>
          </DialogHeader>
          <div className="space-y-4">
            <div className="rounded border border-gray-200 p-3 text-sm text-gray-700">
              Загрузите XLS/XLSX-файл Vidman. Система автоматически определит поставщиков в файле, сопоставит товары по коду и создаст или обновит каждый ПЛК отдельно.
              <div className="mt-2 font-semibold text-gray-900">Филиал: {vidmanReport?.branch || branch || 'не выбран'}</div>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <Input className="max-w-md" type="file" accept=".xlsx,.xls" onChange={(e) => { setVidmanFile(e.target.files?.[0] || null); setVidmanReport(null); setVidmanError(null); }} />
              <Button variant="outline" onClick={previewVidmanImport} disabled={isLoading || vidmanPreviewLoading || vidmanImportLoading || !vidmanFile}>
                {vidmanPreviewLoading ? <RefreshCw className="mr-2 h-4 w-4 animate-spin" /> : null}
                {vidmanPreviewLoading ? 'Анализируем файл...' : 'Предпросмотр'}
              </Button>
              <Button onClick={confirmVidmanImport} disabled={isLoading || vidmanPreviewLoading || vidmanImportLoading || !vidmanReport?.confirmationToken || (vidmanReport.requiresCompletenessOverride && !vidmanAllowIncomplete)}>
                {vidmanImportLoading ? <RefreshCw className="mr-2 h-4 w-4 animate-spin" /> : null}
                {vidmanImportLoading ? 'Импортируем...' : 'Импортировать'}
              </Button>
            </div>
            {vidmanError ? (
              <div role="alert" className="rounded border border-red-300 bg-red-50 p-3 text-sm text-red-800">{vidmanError}</div>
            ) : null}
            {vidmanReport ? (
              <div className="space-y-3">
                <div className="grid grid-cols-2 gap-3 md:grid-cols-6 text-sm">
                  <div><span className="text-gray-500">Строка заголовков</span><div className="font-semibold">{fmtNumber(vidmanReport.headerRow)}</div></div>
                  <div><span className="text-gray-500">Товарных строк</span><div className="font-semibold">{fmtNumber(vidmanReport.totalRows)}</div></div>
                  <div><span className="text-gray-500">Найдено ПЛК</span><div className="font-semibold">{fmtNumber(vidmanReport.detectedSources)}</div></div>
                  <div><span className="text-gray-500">Сопоставлено товаров</span><div className="font-semibold">{fmtNumber(vidmanReport.matchedProducts)}</div></div>
                  <div><span className="text-gray-500">Не найдено кодов</span><div className="font-semibold">{fmtNumber(vidmanReport.unmatchedCodes)}</div></div>
                  <div><span className="text-gray-500">Некорректных цен</span><div className="font-semibold">{fmtNumber(vidmanReport.invalidPrices)}</div></div>
                </div>
                <div className="grid grid-cols-2 gap-3 md:grid-cols-6 text-sm">
                  <div><span className="text-gray-500">Строк</span><div className="font-semibold">{fmtNumber(vidmanReport.totalRows)}</div></div>
                  <div><span className="text-gray-500">Валидных</span><div className="font-semibold">{fmtNumber(vidmanReport.validRows)}</div></div>
                  <div><span className="text-gray-500">Ошибок</span><div className="font-semibold">{fmtNumber(vidmanReport.invalidRows)}</div></div>
                  <div><span className="text-gray-500">Найдено совпадений</span><div className="font-semibold">{fmtNumber(vidmanReport.knownMatchedRows)}</div></div>
                  <div><span className="text-gray-500">На проверку</span><div className="font-semibold">{fmtNumber(vidmanReport.reviewRows)}</div></div>
                  <div><span className="text-gray-500">Опубликовано</span><div className="font-semibold">{fmtNumber(vidmanReport.currentPublishedRows)}</div></div>
                </div>
                {vidmanReport.warnings?.length ? (
                  <div className="rounded border border-amber-300 bg-amber-50 p-3 text-sm text-amber-900">{vidmanReport.warnings.join('; ')}</div>
                ) : null}
                {vidmanReport.sources?.length ? (
                  <div className="max-h-72 overflow-auto rounded border border-gray-200">
                    <table className="admin-table">
                      <thead><tr><th className="px-3 py-2 text-left">ПЛК</th><th className="px-3 py-2 text-left">Статус</th><th className="px-3 py-2 text-left">Позиций с ценой</th><th className="px-3 py-2 text-left">Сопоставлено</th><th className="px-3 py-2 text-left">Не найдено</th><th className="px-3 py-2 text-left">Ошибок</th><th className="px-3 py-2 text-left">Дубликатов</th></tr></thead>
                      <tbody>{vidmanReport.sources.map((source) => <tr key={source.stableKey}><td className="px-3 py-2">{source.name}</td><td className="px-3 py-2">{vidmanStatusLabel(source.status || (source.validPriceRows ? 'ready' : 'skipped_empty'))}</td><td className="px-3 py-2">{fmtNumber(source.validPriceRows)}</td><td className="px-3 py-2">{fmtNumber(source.skuMatchedRows)}</td><td className="px-3 py-2">{fmtNumber(source.skuUnmatchedRows)}</td><td className="px-3 py-2">{fmtNumber(source.invalidRows)}</td><td className="px-3 py-2">{fmtNumber(source.duplicateRows)}</td></tr>)}</tbody>
                    </table>
                  </div>
                ) : null}
                {vidmanReport.results?.length ? (
                  <div className="max-h-64 overflow-auto rounded border border-gray-200">
                    <table className="admin-table">
                      <thead><tr><th className="px-3 py-2 text-left">ПЛК</th><th className="px-3 py-2 text-left">Результат</th><th className="px-3 py-2 text-left">Записано</th><th className="px-3 py-2 text-left">Не найдено</th></tr></thead>
                      <tbody>{vidmanReport.results.map((source) => <tr key={source.stableKey}><td className="px-3 py-2">{source.name}</td><td className="px-3 py-2">{vidmanStatusLabel(source.status)}{source.error || source.message ? `: ${localizeVidmanMessage(source.error || source.message)}` : ''}</td><td className="px-3 py-2">{fmtNumber(source.rowsWritten)}</td><td className="px-3 py-2">{fmtNumber(source.unmatchedRows)}</td></tr>)}</tbody>
                    </table>
                  </div>
                ) : null}
                {vidmanReport.requiresCompletenessOverride ? (
                  <label className="flex items-center gap-2 text-sm text-amber-900">
                    <Checkbox checked={vidmanAllowIncomplete} onCheckedChange={(value) => setVidmanAllowIncomplete(value === true)} />
                    Подтверждаю, что файл содержит полный набор данных, несмотря на небольшое количество строк.
                  </label>
                ) : null}
                {vidmanReport.errors?.length ? (
                  <div className="max-h-40 overflow-auto rounded border border-gray-200 text-sm">
                    {vidmanReport.errors.slice(0, 20).map((row, index) => <div className="border-b p-2" key={`${row.rowNumber}-${index}`}>Строка {row.rowNumber || '—'}: {localizeVidmanMessage(row.message)}</div>)}
                  </div>
                ) : null}
              </div>
            ) : null}
            {vidmanHistory.length ? (
              <div className="max-h-64 overflow-auto rounded border border-gray-200">
                <table className="admin-table">
                  <thead><tr><th className="px-3 py-2 text-left">Статус</th><th className="px-3 py-2 text-left">Файл</th><th className="px-3 py-2 text-left">Строки</th><th className="px-3 py-2 text-left">Дата загрузки</th></tr></thead>
                  <tbody>{vidmanHistory.map((row) => <tr key={row.id}><td className="px-3 py-2">{vidmanStatusLabel(row.status)}</td><td className="px-3 py-2">{row.filename}</td><td className="px-3 py-2">{fmtNumber(row.validRows)} / {fmtNumber(row.totalRows)}</td><td className="px-3 py-2">{formatLocalDateTime(row.startedAt)}</td></tr>)}</tbody>
                </table>
              </div>
            ) : null}
          </div>
        </DialogContent>
      </Dialog>
      <Dialog open={manualDialogOpen} onOpenChange={setManualDialogOpen}>
        <DialogContent className="max-w-4xl">
          <DialogHeader>
            <DialogTitle>Manual PLK imports</DialogTitle>
          </DialogHeader>
          <div className="space-y-4">
            {manualReport?.errors?.length ? (
              <div>
                <div className="text-sm font-medium text-gray-900">Recent errors</div>
                <div className="mt-2 max-h-48 overflow-auto rounded border border-gray-200">
                  <table className="admin-table">
                    <tbody>
                      {manualReport.errors.slice(0, 20).map((row, index) => (
                        <tr key={`${row.rowNumber}-${row.errorCode}-${index}`}>
                          <td className="px-3 py-2 text-sm tabular-nums">{row.rowNumber || ''}</td>
                          <td className="px-3 py-2 text-sm">{row.field}</td>
                          <td className="px-3 py-2 text-sm">{row.errorCode}</td>
                          <td className="px-3 py-2 text-sm">{row.message}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            ) : null}
            <div>
              <div className="text-sm font-medium text-gray-900">History</div>
              <div className="mt-2 max-h-72 overflow-auto rounded border border-gray-200">
                <table className="admin-table">
                  <thead>
                    <tr>
                      <th className="px-3 py-2 text-left text-sm">Status</th>
                      <th className="px-3 py-2 text-left text-sm">File</th>
                      <th className="px-3 py-2 text-left text-sm">Rows</th>
                      <th className="px-3 py-2 text-left text-sm">Matched</th>
                      <th className="px-3 py-2 text-left text-sm">Snapshot</th>
                      <th className="px-3 py-2 text-left text-sm">Started</th>
                    </tr>
                  </thead>
                  <tbody>
                    {manualHistory.length ? manualHistory.map((row) => (
                      <tr key={row.id}>
                        <td className="px-3 py-2 text-sm">{row.status}</td>
                        <td className="px-3 py-2 text-sm">{row.filename}</td>
                        <td className="px-3 py-2 text-sm tabular-nums">{fmtNumber(row.validRows)} / {fmtNumber(row.totalRows)}</td>
                        <td className="px-3 py-2 text-sm tabular-nums">{fmtNumber(row.matchedRows)}</td>
                        <td className="px-3 py-2 text-sm">{row.preservedPreviousSnapshot ? 'preserved' : 'replaced'}</td>
                        <td className="px-3 py-2 text-sm">{formatLocalDateTime(row.startedAt)}</td>
                      </tr>
                    )) : (
                      <tr><td colSpan={6} className="px-3 py-6 text-center text-sm text-gray-500">No import history loaded</td></tr>
                    )}
                  </tbody>
                </table>
              </div>
            </div>
          </div>
        </DialogContent>
      </Dialog>
    </div>
  );
}
