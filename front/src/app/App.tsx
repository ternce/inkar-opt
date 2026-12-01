import { type FormEvent, useEffect, useMemo, useState } from 'react';
import { toast, Toaster } from 'sonner';
import {
  BarChart3,
  BookOpen,
  BriefcaseBusiness,
  Calculator,
  ChevronLeft,
  ChevronRight,
  ClipboardList,
  Database,
  FileText,
  HelpCircle,
  Home,
  ListChecks,
  LogOut,
  Pencil,
  Plus,
  RefreshCw,
  Settings,
  SlidersHorizontal,
  Trash2,
  Users,
  Wrench,
} from 'lucide-react';
import { Button } from './components/ui/button';
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from './components/ui/dialog';
import { PriceListsTab } from './components/PriceListsTab';
import { CompetitorAssignmentTab } from './components/CompetitorAssignmentTab';
import { CompetitorsTab } from './components/CompetitorsTab';
import { ReferencesTab } from './components/ReferencesTab';
import { PricingWorkflowTab } from './components/PricingWorkflowTab';
import { ListsManagementTab } from './components/ListsManagementTab';
import { UniversalListsOverviewTab } from './components/UniversalListsOverviewTab';
import { ContractorsTab } from './components/ContractorsTab';
import { PricingRulesTab } from './components/PricingRulesTab';
import { AnalyticsTab } from './components/AnalyticsTab';
import { ReportsTab } from './components/ReportsTab';
import { UserGuideTab } from './components/UserGuideTab';
import { VidmanMatchingReviewTab } from './components/VidmanMatchingReviewTab';
import { VidmanInternalCoverageTab } from './components/VidmanInternalCoverageTab';
import { SapProvisorMatchingTab } from './components/SapProvisorMatchingTab';
import { SUPPORTED_CITIES, isSupportedCity } from './supportedCities';
import {
  competitorFreshnessClassName,
  competitorFreshnessLabel,
  competitorLastDataReplacement,
  competitorLastSuccessfulCheck,
  competitorPriceDate,
  formatLocalDate,
  formatLocalDateTime,
} from './competitorTimestamps';
import { previewGeneratedPriceFormatCode } from './priceFormatCodeRepair';

interface PriceFormat {
  id: string;
  name: string;
  code: string;
  branch: string;
  priceListType?: string | null;
  sapBranchCode?: string | null;
  sequenceNumber?: number | null;
}

type CurrentUser = {
  id: number;
  username: string;
  displayName: string;
  role: string;
  isReadOnly: boolean;
  canSeeAllBranches: boolean;
  canWrite: boolean;
  branches: Array<{ branchId: string; branchName: string }>;
};

type NavigationKey =
  | 'home'
  | 'pricing-workflow'
  | 'pricelists'
  | 'competitors'
  | 'lists'
  | 'universal-lists'
  | 'contractors'
  | 'settings'
  | 'pricing'
  | 'references'
  | 'competitor-domain'
  | 'vidman-review'
  | 'vidman-internal-coverage'
  | 'sap-provisor-matching'
  | 'analytics'
  | 'reports'
  | 'help';

type NavigationItem = {
  key: NavigationKey;
  label: string;
  description: string;
  icon: typeof Home;
  adminOnly?: boolean;
};

type PricingContextState = {
  branch: string;
  region: string;
  priceFormatCode: string;
};

type FormatDashboardRow = {
  code: string;
  name: string;
  branch: string;
  priceListType?: string | null;
  sapBranchCode?: string | null;
  sequenceNumber?: number | null;
  pricingRule: string;
  status: string;
  lastGeneratedAt: string;
  lastActivationDate: string;
  user: string;
  dataStatus: string;
};

const navigationItems: NavigationItem[] = [
  { key: 'home', label: 'Начальная страница', description: 'Рабочий экран менеджера по выбранному филиалу', icon: Home },
  { key: 'pricing-workflow', label: 'Формирование прайс-листа', description: 'Пошаговый workflow формирования нового прайса', icon: Calculator },
  { key: 'pricelists', label: 'Сформированные прайс-листы', description: 'Просмотр, анализ и экспорт рассчитанных прайс-листов', icon: FileText },
  { key: 'competitors', label: 'Назначение ПЛК', description: 'Выбор источников конкурентов для расчёта', icon: ClipboardList },
  { key: 'lists', label: 'Работа со списками', description: 'Ограничения, фиксированные цены и списочные правила', icon: ListChecks },
  { key: 'universal-lists', label: 'Универсальные списки', description: 'Обзор активных списков, привязок к ЦФ и влияния на формирование', icon: BookOpen },
  { key: 'contractors', label: 'Контрагенты', description: 'Контрагенты, холдинги и связанные данные', icon: BriefcaseBusiness },
  { key: 'settings', label: 'Настройки', description: 'Общие настройки модуля и служебные параметры', icon: Settings },
  { key: 'pricing', label: 'Ценообразование', description: 'Правила ЦО, шаблоны наценок, прогибы и округления', icon: SlidersHorizontal },
  { key: 'references', label: 'Справочники', description: 'Загрузка, статусы и история обновления справочников', icon: Database },
  { key: 'competitor-domain', label: 'Конкуренты', description: 'Прайс-листы конкурентов, персентили и соответствия кодов', icon: Users },
  { key: 'analytics', label: 'Итоги ЦО', description: 'Итоги переоценки, изменения цен и причины расчёта', icon: BarChart3 },
  { key: 'reports', label: 'Отчёты', description: 'Аналитические отчёты по результатам расчёта цен', icon: BarChart3 },
  { key: 'sap-provisor-matching', label: 'SAP → Provisor · Ручное сопоставление', description: 'Техническое ручное сопоставление товаров SAP с официальным каталогом Provisor', icon: Wrench, adminOnly: true },
];

navigationItems.push({
  key: 'help',
  label: 'Помощь',
  description: 'Руководство пользователя для сотрудников аптеки',
  icon: HelpCircle,
});

const parseJsonOrNull = (text: string) => {
  try {
    return text ? JSON.parse(text) : null;
  } catch {
    return null;
  }
};

const fmtDate = (value: any) => {
  if (!value) return '—';
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return String(value);
  return parsed.toLocaleString('ru-RU');
};

const branchKey = (value: any) => String(value || '').trim().toLocaleLowerCase('ru-RU');

const isSameBranch = (left: any, right: any) => branchKey(left) === branchKey(right);

const uniqueByBranch = (branches: string[]) =>
  Array.from(new Map(branches.map((branch) => [branchKey(branch), branch])).values());

const statusLabel = (value: any) => {
  const text = String(value || '').toLowerCase();
  if (['fresh', 'success', 'ok', 'актуально'].includes(text)) return 'актуально';
  if (['error', 'ошибка'].includes(text)) return 'ошибка';
  if (['stale', 'missing', 'устарело'].includes(text)) return 'устарело';
  if (['running'].includes(text)) return 'обновляется';
  return value || 'устарело';
};

const freshnessClassName = (value: any) => {
  const label = statusLabel(value);
  if (label === 'актуально') return 'ok';
  if (label === 'ошибка') return 'bad';
  if (label === 'обновляется') return 'warn';
  return '';
};

export default function App() {
  const [priceFormats, setPriceFormats] = useState<PriceFormat[]>([]);
  const [currentUser, setCurrentUser] = useState<CurrentUser | null>(null);
  const [authChecked, setAuthChecked] = useState(false);
  const [selectedBranch, setSelectedBranch] = useState(() => localStorage.getItem('selectedBranch') || '');
  const [selectedFormat, setSelectedFormat] = useState<PriceFormat | null>(null);
  const [selectedPricingContext, setSelectedPricingContext] = useState<PricingContextState | null>(null);
  const [activeSection, setActiveSection] = useState<NavigationKey>('home');
  const [pricingInitialTab, setPricingInitialTab] = useState('rules');
  const [focusedPriceListNumber, setFocusedPriceListNumber] = useState('');
  const [sidebarWidth, setSidebarWidth] = useState(() => Number(localStorage.getItem('sidebarWidth') || 320));
  const [sidebarCollapsed, setSidebarCollapsed] = useState(() => localStorage.getItem('sidebarCollapsed') === '1');
  const [isResizingSidebar, setIsResizingSidebar] = useState(false);

  const branchOptions = useMemo(
    () => uniqueByBranch([...SUPPORTED_CITIES]),
    []
  );

  const branchFormats = useMemo(
    () => priceFormats.filter((format) => !selectedBranch || isSameBranch(format.branch, selectedBranch)),
    [priceFormats, selectedBranch]
  );

  const activeItem = useMemo(
    () => navigationItems.find((item) => item.key === activeSection) || navigationItems[0],
    [activeSection]
  );

  const normalizeFormats = (data: any): PriceFormat[] => (
    Array.isArray(data)
      ? data.map((x: any, idx: number) => ({
          id: String(x.id ?? idx + 1),
          name: String(x.name ?? ''),
          code: String(x.code ?? ''),
          branch: String(x.branch ?? ''),
          priceListType: x.priceListType ?? null,
          sapBranchCode: x.sapBranchCode ?? null,
          sequenceNumber: x.sequenceNumber ?? null,
        }))
      : []
  );

  const loadPriceFormats = async () => {
    const formatsRes = await fetch('/api/price-formats');
    const formatsText = await formatsRes.text();
    return normalizeFormats(parseJsonOrNull(formatsText));
  };

  const applyInitialFormats = (items: PriceFormat[]) => {
    const storedBranchHasFormats = selectedBranch && isSupportedCity(selectedBranch) && items.some((format) => isSameBranch(format.branch, selectedBranch));
    const firstSupportedFormat = items.find((format) => isSupportedCity(format.branch));
    const firstBranch = storedBranchHasFormats ? selectedBranch : (firstSupportedFormat?.branch || SUPPORTED_CITIES[0]);
    const firstFormat = items.find((format) => isSameBranch(format.branch, firstBranch)) || items[0] || null;
    setPriceFormats(items);
    setSelectedBranch(firstBranch);
    setSelectedFormat((prev) => {
      if (prev && items.some((format) => format.code === prev.code && isSameBranch(format.branch, firstBranch))) return prev;
      return firstFormat;
    });
  };

  const loadApplication = async () => {
    const userRes = await fetch('/api/current-user');
    const userText = await userRes.text();
    const userData = parseJsonOrNull(userText);
    if (userRes.status === 401) {
      setCurrentUser(null);
      setAuthChecked(true);
      return;
    }
    if (userRes.ok && userData) {
      setCurrentUser(userData);
      applyInitialFormats(await loadPriceFormats());
    }
    setAuthChecked(true);
  };

  useEffect(() => {
    void loadApplication();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!selectedBranch || !priceFormats.length) return;
    const currentStillValid = selectedFormat && isSameBranch(selectedFormat.branch, selectedBranch);
    if (!currentStillValid && branchFormats.length > 0) {
      setSelectedFormat(branchFormats[0] || null);
    }
    localStorage.setItem('selectedBranch', selectedBranch);
  }, [branchFormats, priceFormats.length, selectedBranch, selectedFormat]);

  useEffect(() => {
    setSelectedPricingContext(
      selectedFormat
        ? {
            branch: selectedBranch || selectedFormat.branch,
            region: selectedBranch || selectedFormat.branch,
            priceFormatCode: selectedFormat.code,
          }
        : null
    );
  }, [selectedBranch, selectedFormat]);

  useEffect(() => {
    if (!isResizingSidebar) return;
    const onMove = (event: MouseEvent) => {
      const next = Math.min(520, Math.max(270, event.clientX));
      setSidebarWidth(next);
      localStorage.setItem('sidebarWidth', String(next));
    };
    const onUp = () => setIsResizingSidebar(false);
    window.addEventListener('mousemove', onMove);
    window.addEventListener('mouseup', onUp);
    document.body.style.cursor = 'col-resize';
    document.body.style.userSelect = 'none';
    return () => {
      window.removeEventListener('mousemove', onMove);
      window.removeEventListener('mouseup', onUp);
      document.body.style.cursor = '';
      document.body.style.userSelect = '';
    };
  }, [isResizingSidebar]);

  const toggleSidebar = () => {
    setSidebarCollapsed((prev) => {
      localStorage.setItem('sidebarCollapsed', prev ? '0' : '1');
      return !prev;
    });
  };

  const openSection = (section: NavigationKey) => {
    if (section === 'pricing') setPricingInitialTab('rules');
    setActiveSection(section);
  };

  const openPriceFormatEditor = (next: PriceFormat) => {
    setSelectedFormat(next);
    setPricingInitialTab('format');
    setActiveSection('pricing');
  };

  const openGeneratedPriceList = (priceListNumber: string) => {
    setFocusedPriceListNumber(priceListNumber);
    setActiveSection('pricelists');
  };

  const openGeneratedAnalytics = (priceListNumber: string) => {
    setFocusedPriceListNumber(priceListNumber);
    setActiveSection('analytics');
  };

  const selectBranch = (branch: string) => {
    setSelectedBranch(branch);
    const firstFormat = priceFormats.find((format) => isSameBranch(format.branch, branch));
    if (firstFormat) setSelectedFormat(firstFormat);
  };

  const handleFormatCreated = async (created: PriceFormat) => {
    const items = await loadPriceFormats();
    const next = items.find((item) => item.code === created.code) || created;
    setPriceFormats(items.length ? items : (prev) => [...prev, next]);
    setSelectedBranch(next.branch || '');
    setSelectedFormat(next);
    setActiveSection('home');
  };

  const handleFormatDeleted = async (deletedCode: string) => {
    const items = await loadPriceFormats();
    setPriceFormats(items);
    setSelectedFormat((prev) => {
      if (prev && prev.code !== deletedCode && items.some((item) => item.code === prev.code)) return prev;
      return items.find((item) => isSameBranch(item.branch, selectedBranch)) || items[0] || null;
    });
  };

  const handleFormatUpdated = async (updated: PriceFormat) => {
    const items = await loadPriceFormats();
    setPriceFormats(items);
    setSelectedFormat((prev) => {
      const next = items.find((item) => item.code === updated.code) || updated;
      return prev?.code === updated.code ? next : prev;
    });
  };

  const handleLogin = async (username: string, password: string) => {
    const res = await fetch('/api/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username, password }),
    });
    const text = await res.text();
    const data = parseJsonOrNull(text);
    if (!res.ok) throw new Error(data?.detail || 'Invalid username or password');
    setCurrentUser(data);
    applyInitialFormats(await loadPriceFormats());
  };

  const handleLogout = async () => {
    await fetch('/api/auth/logout', { method: 'POST' });
    setCurrentUser(null);
    setPriceFormats([]);
    setSelectedFormat(null);
  };

  if (!authChecked) {
    return (
      <div className="min-h-screen bg-gray-50 flex items-center justify-center text-sm text-gray-700">
        Загрузка...
      </div>
    );
  }

  if (!currentUser) {
    return <LoginScreen onLogin={handleLogin} />;
  }

  if (!selectedFormat) {
    return (
      <div className="min-h-screen bg-gray-50 flex items-center justify-center text-sm text-gray-700">
        Нет ценовых форматов. Загрузите данные и обновите страницу.
      </div>
    );
  }

  const renderSection = () => {
    switch (activeSection) {
      case 'home':
        return (
          <HomeDashboard
            branch={selectedBranch}
            branchFormats={branchFormats}
            format={selectedFormat}
            onBranchChange={selectBranch}
            onFormatChange={setSelectedFormat}
            onFormatCreated={handleFormatCreated}
            onFormatDeleted={handleFormatDeleted}
            onFormatUpdated={handleFormatUpdated}
            onFormatEdit={openPriceFormatEditor}
            onNavigate={openSection}
          />
        );
      case 'pricing-workflow':
        return (
          <PricingWorkflowTab
            selectedFormatCode={selectedFormat.code}
            branch={selectedBranch}
            priceFormats={priceFormats}
            onFormatChange={setSelectedFormat}
            onNavigate={openSection}
            onOpenPriceList={openGeneratedPriceList}
            onOpenAnalytics={openGeneratedAnalytics}
            isReadOnly={Boolean(currentUser?.isReadOnly)}
          />
        );
      case 'pricelists':
        return <PriceListsTab formatCode={selectedFormat.code} initialPriceListNumber={focusedPriceListNumber} />;
      case 'competitors':
        return (
          <CompetitorAssignmentTab
            formatCode={selectedFormat.code}
            branch={selectedBranch}
            priceFormats={priceFormats}
            onFormatChange={setSelectedFormat}
            onNavigate={openSection}
          />
        );
      case 'lists':
        return <ListsManagementTab priceFormats={priceFormats} selectedFormatCode={selectedFormat.code} />;
      case 'universal-lists':
        return <UniversalListsOverviewTab />;
      case 'contractors':
        return (
          <ContractorsTab
            branch={selectedBranch}
            selectedFormatCode={selectedFormat.code}
            priceFormats={priceFormats}
            onNavigate={openSection}
          />
        );
      case 'settings':
        return <SettingsOverview onNavigate={openSection} />;
      case 'pricing':
        return <PricingRulesTab formatCode={selectedFormat.code} initialTab={pricingInitialTab} onNavigate={openSection} />;
      case 'references':
        return <ReferencesTab isReadOnly={Boolean(currentUser?.isReadOnly)} canCreateProducts={currentUser?.role === 'admin'} />;
      case 'competitor-domain':
        return <CompetitorsTab formatCode={selectedFormat.code} branch={selectedBranch} currentUser={currentUser} />;
      case 'vidman-review':
        return <VidmanMatchingReviewTab isReadOnly={Boolean(currentUser?.isReadOnly)} />;
      case 'vidman-internal-coverage':
        return <VidmanInternalCoverageTab isReadOnly={Boolean(currentUser?.isReadOnly)} />;
      case 'sap-provisor-matching':
        return currentUser.role === 'admin' ? <SapProvisorMatchingTab /> : null;
      case 'analytics':
        return (
          <AnalyticsTab
            branch={selectedBranch}
            selectedFormatCode={selectedFormat.code}
            initialPriceListNumber={focusedPriceListNumber}
            onNavigate={openSection}
          />
        );
      case 'reports':
        return (
          <ReportsTab
            branch={selectedBranch}
            selectedFormatCode={selectedFormat.code}
            priceFormats={priceFormats}
          />
        );
      case 'help':
        return <UserGuideTab onNavigate={(section) => openSection(section)} />;
      default:
        return (
          <HomeDashboard
            branch={selectedBranch}
            branchFormats={branchFormats}
            format={selectedFormat}
            onBranchChange={selectBranch}
            onFormatChange={setSelectedFormat}
            onFormatCreated={handleFormatCreated}
            onFormatDeleted={handleFormatDeleted}
            onFormatEdit={openPriceFormatEditor}
            onNavigate={openSection}
          />
        );
    }
  };

  return (
    <div className="app-shell">
      <Toaster position="top-right" richColors />
      <header className="app-header">
        <div>
          <h1>Модуль ценообразования</h1>
          <p>Рабочее пространство менеджера ЦО: филиал, ценовые форматы, прайсы и готовность данных</p>
        </div>
        <div className="app-user-panel">
          <div>
            <strong>{currentUser.displayName || currentUser.username}</strong>
            <span>{currentUser.role}</span>
          </div>
          <Button type="button" variant="outline" size="sm" onClick={handleLogout} title="Выйти">
            <LogOut className="h-4 w-4" />
          </Button>
        </div>
      </header>

      <div className="app-main">
        <aside
          className={`app-sidebar ${sidebarCollapsed ? 'collapsed' : ''}`}
          style={{ width: sidebarCollapsed ? 0 : sidebarWidth }}
        >
          <div className="app-sidebar-scroll">
            <button type="button" onClick={toggleSidebar} className="sidebar-collapse" title="Свернуть панель">
              <ChevronLeft className="h-4 w-4" />
            </button>

            <div className="sidebar-section-label">Филиал / регион</div>
            <select className="branch-select" value={selectedBranch} onChange={(event) => selectBranch(event.target.value)}>
              {branchOptions.map((branch) => (
                <option key={branch} value={branch}>
                  {branch || 'Без филиала'}
                </option>
              ))}
            </select>

            <div className="sidebar-section-label">Ценовые форматы</div>
            <div className="format-list">
              {branchFormats.length ? (
                branchFormats.map((format) => (
                  <button
                    key={format.id}
                    type="button"
                    onClick={() => setSelectedFormat(format)}
                    className={`format-item ${selectedFormat.code === format.code ? 'active' : ''}`}
                  >
                    <span className="format-name">{format.name || format.code}</span>
                    <span className="format-meta">{format.code} · {format.branch || 'Без филиала'}</span>
                  </button>
                ))
              ) : (
                <div className="sidebar-empty">Для выбранного филиала нет ценовых форматов</div>
              )}
            </div>

            <div className="sidebar-section-label">Разделы</div>
            <nav className="sidebar-nav">
              {navigationItems.filter((item) => !item.adminOnly || currentUser.role === 'admin').map((item) => {
                const Icon = item.icon;
                return (
                  <button
                    key={item.key}
                    onClick={() => openSection(item.key)}
                    className={`sidebar-nav-item ${activeSection === item.key ? 'active' : ''}`}
                    type="button"
                  >
                    <Icon className="h-4 w-4" />
                    <span>{item.label}</span>
                  </button>
                );
              })}
            </nav>
          </div>
          <div
            role="separator"
            aria-orientation="vertical"
            onMouseDown={() => setIsResizingSidebar(true)}
            className="sidebar-resizer"
          />
        </aside>

        {sidebarCollapsed ? (
          <button type="button" onClick={toggleSidebar} className="sidebar-open" title="Открыть панель">
            <ChevronRight className="h-4 w-4" />
          </button>
        ) : null}

        <main className="app-content">
          <section className="page-heading">
            <div>
              <h2>{activeItem.label}</h2>
              <p>{activeItem.description}</p>
            </div>
            <div className="page-context-pill">
              <span>{currentUser?.role || 'admin'}</span>
              <span>{selectedPricingContext?.branch || 'Без филиала'}</span>
              <strong>{selectedPricingContext?.priceFormatCode || selectedFormat.code}</strong>
            </div>
          </section>
          {renderSection()}
        </main>
      </div>
    </div>
  );
}

function LoginScreen({ onLogin }: { onLogin: (username: string, password: string) => Promise<void> }) {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState('');
  const [isSubmitting, setIsSubmitting] = useState(false);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setError('');
    setIsSubmitting(true);
    try {
      await onLogin(username.trim(), password);
    } catch {
      setError('Invalid username or password');
    } finally {
      setIsSubmitting(false);
    }
  };

  return (
    <div className="login-screen">
      <form className="login-panel" onSubmit={submit}>
        <div>
          <h1>INKAR OPT</h1>
          <p>Вход в модуль ценообразования</p>
        </div>
        <label>
          <span>Логин</span>
          <input value={username} onChange={(event) => setUsername(event.target.value)} autoComplete="username" autoFocus />
        </label>
        <label>
          <span>Пароль</span>
          <input value={password} onChange={(event) => setPassword(event.target.value)} type="password" autoComplete="current-password" />
        </label>
        {error ? <div className="login-error">{error}</div> : null}
        <Button type="submit" disabled={isSubmitting || !username.trim() || !password}>
          Войти
        </Button>
      </form>
    </div>
  );
}

function HomeDashboard({
  branch,
  branchFormats,
  format,
  onBranchChange,
  onFormatChange,
  onFormatCreated,
  onFormatDeleted,
  onFormatUpdated,
  onFormatEdit,
  onNavigate,
}: {
  branch: string;
  branchFormats: PriceFormat[];
  format: PriceFormat;
  onBranchChange: (branch: string) => void;
  onFormatChange: (format: PriceFormat) => void;
  onFormatCreated: (format: PriceFormat) => Promise<void>;
  onFormatDeleted: (code: string) => Promise<void>;
  onFormatUpdated: (format: PriceFormat) => Promise<void>;
  onFormatEdit: (format: PriceFormat) => void;
  onNavigate: (section: NavigationKey) => void;
}) {
  const [settings, setSettings] = useState<any | null>(null);
  const [priceLists, setPriceLists] = useState<any[]>([]);
  const [formatRows, setFormatRows] = useState<FormatDashboardRow[]>([]);
  const [assignedSources, setAssignedSources] = useState<any[]>([]);
  const [referenceStatuses, setReferenceStatuses] = useState<any[]>([]);
  const [showCreateFormat, setShowCreateFormat] = useState(false);
  const [newFormatName, setNewFormatName] = useState('');
  const [newFormatBranch, setNewFormatBranch] = useState(branch || format.branch || '');
  const [newFormatType, setNewFormatType] = useState('ИПЛ');
  const [newFormatRule, setNewFormatRule] = useState('');
  const [pricingRules, setPricingRules] = useState<any[]>([]);
  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [editingFormat, setEditingFormat] = useState<PriceFormat | null>(null);
  const [editingFormatName, setEditingFormatName] = useState('');
  const [editingFormatRepairCode, setEditingFormatRepairCode] = useState(false);
  const [editingFormatType, setEditingFormatType] = useState('ИПЛ');
  const [editingFormatBranch, setEditingFormatBranch] = useState('');
  const [editingFormatSequence, setEditingFormatSequence] = useState('');

  const load = async () => {
    setIsLoading(true);
    setError(null);
    try {
      const [settingsRes, listsRes, sourcesRes, refsRes, rulesRes] = await Promise.all([
        fetch(`/api/price-formats/${encodeURIComponent(format.code)}/settings`),
        fetch(`/api/price-lists?format_code=${encodeURIComponent(format.code)}`),
        fetch(`/api/competitors/price-lists?format_code=${encodeURIComponent(format.code)}`),
        fetch('/api/references/status'),
        fetch('/api/pricing-rules'),
      ]);
      const [settingsText, listsText, sourcesText, refsText, rulesText] = await Promise.all([
        settingsRes.text(),
        listsRes.text(),
        sourcesRes.text(),
        refsRes.text(),
        rulesRes.text(),
      ]);
      const settingsData = parseJsonOrNull(settingsText);
      const listsData = parseJsonOrNull(listsText);
      const sourcesData = parseJsonOrNull(sourcesText);
      const refsData = parseJsonOrNull(refsText);
      const rulesData = parseJsonOrNull(rulesText);
      if (!settingsRes.ok) throw new Error(settingsData?.detail || settingsText || 'Не удалось загрузить настройки формата');
      if (!listsRes.ok) throw new Error(listsData?.detail || listsText || 'Не удалось загрузить прайс-листы');
      if (!sourcesRes.ok) throw new Error(sourcesData?.detail || sourcesText || 'Не удалось загрузить ПЛК');
      if (!refsRes.ok) throw new Error(refsData?.detail || refsText || 'Не удалось загрузить статусы справочников');

      const selectedLists = Array.isArray(listsData) ? listsData : [];
      const selectedSources = Array.isArray(sourcesData) ? sourcesData.filter((row: any) => row.isSelected) : [];
      const refs = Array.isArray(refsData) ? refsData : [];
      if (rulesRes.ok) setPricingRules(Array.isArray(rulesData) ? rulesData : []);

      setSettings(settingsData || null);
      setPriceLists(selectedLists.slice(0, 6));
      setAssignedSources(selectedSources.slice(0, 8));
      setReferenceStatuses(refs);

      const rows = await Promise.all(
        branchFormats.map(async (priceFormat) => {
          const [formatSettingsRes, formatListsRes] = await Promise.all([
            fetch(`/api/price-formats/${encodeURIComponent(priceFormat.code)}/settings`),
            fetch(`/api/price-lists?format_code=${encodeURIComponent(priceFormat.code)}`),
          ]);
          const [formatSettingsText, formatListsText] = await Promise.all([
            formatSettingsRes.text(),
            formatListsRes.text(),
          ]);
          const formatSettings = parseJsonOrNull(formatSettingsText) || {};
          const formatLists = parseJsonOrNull(formatListsText);
          const last = Array.isArray(formatLists) ? formatLists[0] : null;
          return {
            code: priceFormat.code,
            name: priceFormat.name || priceFormat.code,
            branch: priceFormat.branch,
            priceListType: priceFormat.priceListType ?? null,
            sapBranchCode: priceFormat.sapBranchCode ?? null,
            sequenceNumber: priceFormat.sequenceNumber ?? null,
            pricingRule: formatSettings.pricingRuleName || formatSettings.pricingRule || '—',
            status: 'Активен',
            lastGeneratedAt: last?.date || '',
            lastActivationDate: last?.activationDate || '',
            user: last?.user || '',
            dataStatus: buildDataStatus(refs, priceFormat.branch),
          };
        })
      );
      setFormatRows(rows);
    } catch (e: any) {
      setError(e?.message || 'Ошибка загрузки начальной страницы');
    } finally {
      setIsLoading(false);
    }
  };

  useEffect(() => {
    void load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [format.code, branch, branchFormats.map((item) => item.code).join('|')]);

  const referenceRows = useMemo(() => {
    const wanted = [
      ['stock', 'Остатки'],
      ['cost', 'Себестоимость'],
      ['rating_global', 'Рейтинг общий'],
      ['rating_local', 'Рейтинг локальный'],
    ];
    return wanted.map(([code, label]) => {
      const rows = referenceStatuses.filter(
        (row) => row.dataType === code && (!branch || isSameBranch(row.branchName, branch))
      );
      const latest = rows
        .filter((row) => row.lastUpdatedAt)
        .sort((a, b) => String(b.lastUpdatedAt).localeCompare(String(a.lastUpdatedAt)))[0];
      const status = latest?.freshness || latest?.status || (rows.length ? rows[0]?.status : 'missing');
      return {
        code,
        label,
        status,
        updatedAt: latest?.lastUpdatedAt || '',
        rowsCount: rows.reduce((sum, row) => sum + Number(row.rowsCount || 0), 0),
      };
    });
  }, [branch, referenceStatuses]);

  useEffect(() => {
    const nextBranch = branch || format.branch || '';
    setNewFormatBranch(isSupportedCity(nextBranch) ? nextBranch : SUPPORTED_CITIES[0]);
  }, [branch, format.branch]);

  const createPriceFormat = async () => {
    setIsLoading(true);
    setError(null);
    try {
      const selectedRule = pricingRules.find((rule) => String(rule.id) === newFormatRule);
      const res = await fetch('/api/price-formats', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name: newFormatName.trim(),
          branch: newFormatBranch.trim(),
          priceListType: newFormatType,
          pricingRuleId: newFormatRule || undefined,
          pricingRule: selectedRule?.name || '',
        }),
      });
      const text = await res.text();
      const data = parseJsonOrNull(text);
      if (!res.ok) throw new Error(data?.detail || text || 'Не удалось создать ценовой формат');
      await onFormatCreated({
        id: String(data?.id ?? data?.code ?? newFormatName),
        code: String(data?.code ?? '').trim(),
        name: String(data?.name ?? newFormatName).trim(),
        branch: String(data?.branch ?? newFormatBranch).trim(),
        priceListType: data?.priceListType ?? null,
        sapBranchCode: data?.sapBranchCode ?? null,
        sequenceNumber: data?.sequenceNumber ?? null,
      });
      setShowCreateFormat(false);
      setNewFormatName('');
      setNewFormatType('ИПЛ');
      setNewFormatRule('');
      await load();
    } catch (e: any) {
      setError(e?.message || 'Ошибка создания ценового формата');
    } finally {
      setIsLoading(false);
    }
  };

  const openBasicEditModal = (code: string) => {
    const next = branchFormats.find((item) => item.code === code);
    if (!next) return;
    setEditingFormat(next);
    setEditingFormatName(next.name || next.code);
    setEditingFormatRepairCode(false);
    setEditingFormatType(next.priceListType || 'ИПЛ');
    setEditingFormatBranch(isSupportedCity(next.branch) ? next.branch : (branch || SUPPORTED_CITIES[0]));
    setEditingFormatSequence(next.sequenceNumber ? String(next.sequenceNumber) : '');
  };

  const saveBasicEdit = async () => {
    if (!editingFormat) return;
    const nextName = editingFormatName.trim();
    if (!nextName) {
      setError('Название обязательно.');
      return;
    }
    setIsLoading(true);
    setError(null);
    try {
      const res = await fetch(`/api/price-formats/${encodeURIComponent(editingFormat.code)}/settings`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name: nextName,
          ...(editingFormatRepairCode
            ? {
                repairGeneratedCode: true,
                priceListType: editingFormatType,
                branch: editingFormatBranch,
                sequenceNumber: editingFormatSequence,
              }
            : {
                code: editingFormat.code,
                branch: editingFormat.branch,
                priceListType: editingFormat.priceListType ?? undefined,
                sapBranchCode: editingFormat.sapBranchCode ?? undefined,
                sequenceNumber: editingFormat.sequenceNumber ?? undefined,
              }),
        }),
      });
      const text = await res.text();
      const data = parseJsonOrNull(text);
      if (!res.ok) throw new Error(data?.detail || text || 'Не удалось сохранить ЦФ');
      const updated = {
        ...editingFormat,
        code: String(data?.code ?? editingFormat.code),
        name: String(data?.name ?? nextName),
        branch: String(data?.branch ?? editingFormat.branch),
        priceListType: data?.priceListType ?? editingFormat.priceListType,
        sapBranchCode: data?.sapBranchCode ?? editingFormat.sapBranchCode,
        sequenceNumber: data?.sequenceNumber ?? editingFormat.sequenceNumber,
      };
      await onFormatUpdated(updated);
      setEditingFormat(null);
      setEditingFormatName('');
      await load();
      toast.success('ЦФ сохранён.');
    } catch (e: any) {
      setError(e?.message || 'Ошибка сохранения ЦФ');
    } finally {
      setIsLoading(false);
    }
  };

  const openPriceFormatSettings = (code: string) => {
    const next = branchFormats.find((item) => item.code === code);
    if (next) onFormatEdit(next);
  };

  const dependencyLabels: Record<string, string> = {
    price_lists: 'сформированные прайс-листы',
    pricing_workflow_runs: 'история расчётов',
    counterparty_price_formats: 'привязки контрагентов',
    integrity: 'связанные данные',
  };

  const formatDeleteConflict = (detail: any, fallback: string) => {
    const rawDependencies = detail?.dependencies;
    const dependencies = rawDependencies && !Array.isArray(rawDependencies) && typeof rawDependencies === 'object'
      ? Object.entries(rawDependencies)
          .filter(([, value]) => Number(value) > 0)
          .map(([key, value]) => `${dependencyLabels[key] || key}: ${value}`)
          .join(', ')
      : '';
    const message = typeof detail?.message === 'string'
      ? detail.message
      : typeof detail === 'string'
        ? detail
        : fallback;
    return dependencies ? `${message} ${dependencies}.` : message;
  };

  const closeBasicEditModal = (open: boolean) => {
    if (open) return;
    setEditingFormat(null);
    setEditingFormatName('');
    setEditingFormatRepairCode(false);
    setEditingFormatSequence('');
  };

  const deletePriceFormat = async (row: FormatDashboardRow) => {
    let previewText = 'Будут удалены настройки ЦФ, назначения ПЛК и связанные служебные данные. Сформированные прайс-листы и история расчётов будут сохранены и отвязаны от ЦФ.';
    try {
      const previewRes = await fetch(`/api/price-formats/${encodeURIComponent(row.code)}/delete-preview`);
      const preview = parseJsonOrNull(await previewRes.text());
      const blockers = preview?.blockers && typeof preview.blockers === 'object'
        ? Object.entries(preview.blockers).filter(([, value]) => Number(value) > 0)
        : [];
      if (blockers.length) {
        previewText += `\n\nНельзя безопасно отвязать: ${blockers.map(([key, value]) => `${dependencyLabels[key] || key}: ${value}`).join(', ')}.`;
      }
    } catch {
      // Preview is advisory; deletion endpoint still enforces the transaction.
    }
    const confirmed = window.confirm(`Удалить ценовой формат ${row.code}?\n\n${previewText}`);
    if (!confirmed) return;
    setIsLoading(true);
    setError(null);
    try {
      const res = await fetch(`/api/price-formats/${encodeURIComponent(row.code)}`, { method: 'DELETE' });
      const text = await res.text();
      const data = parseJsonOrNull(text);
      if (!res.ok) {
        throw new Error(formatDeleteConflict(data?.detail, 'Не удалось удалить ЦФ'));
      }
      await onFormatDeleted(row.code);
      await load();
      toast.success('ЦФ удалён.');
    } catch (e: any) {
      setError(e?.message || 'Ошибка удаления ЦФ');
    } finally {
      setIsLoading(false);
    }
  };

  const latestPriceList = priceLists[0] || null;
  const freshReferences = referenceRows.filter((row) => statusLabel(row.status) === 'актуально').length;
  const staleReferences = referenceRows.length - freshReferences;

  return (
    <div className="home-workspace">
      {error ? <div className="dashboard-alert">{error}</div> : null}

      <section className="context-panel">
        <div>
          <div className="eyebrow">Рабочий контекст</div>
          <h3>{branch || 'Филиал не выбран'}</h3>
          <p>{format.code} · {format.name || format.code}</p>
        </div>
        <div className="context-controls">
          <label>
            <span>Филиал / регион</span>
            <select value={branch} onChange={(event) => onBranchChange(event.target.value)}>
              {SUPPORTED_CITIES.map((item) => (
                <option key={item} value={item}>{item || 'Без филиала'}</option>
              ))}
            </select>
          </label>
          <label>
            <span>Ценовой формат</span>
            <select value={format.code} onChange={(event) => {
              const next = branchFormats.find((item) => item.code === event.target.value);
              if (next) onFormatChange(next);
            }}>
              {branchFormats.map((item) => (
                <option key={item.code} value={item.code}>{item.code}</option>
              ))}
            </select>
          </label>
          <Button variant="outline" size="sm" onClick={load} disabled={isLoading}>
            <RefreshCw className={`mr-2 h-4 w-4 ${isLoading ? 'animate-spin' : ''}`} />
            Обновить
          </Button>
          <Button size="sm" onClick={() => setShowCreateFormat((value) => !value)} className="bg-blue-600 hover:bg-blue-700">
            <Plus className="mr-2 h-4 w-4" />
            Создать ценовой формат
          </Button>
        </div>
      </section>

      {showCreateFormat ? (
        <section className="dashboard-card dashboard-wide">
          <div className="card-title-row">
            <h3>Создать ценовой формат</h3>
            <Button variant="ghost" size="sm" onClick={() => setShowCreateFormat(false)}>Закрыть</Button>
          </div>
          <div className="grid grid-cols-1 gap-3 md:grid-cols-4">
            <label>
              <span className="text-xs font-medium text-gray-500">Тип прайс-листа</span>
              <select className="mt-1 w-full rounded-md border border-gray-300 px-3 py-2 text-sm" value={newFormatType} onChange={(event) => setNewFormatType(event.target.value)}>
                <option value="ИПЛ">ИПЛ</option>
                <option value="ГПЛ">ГПЛ</option>
              </select>
            </label>
            <label>
              <span className="text-xs font-medium text-gray-500">Название</span>
              <input className="mt-1 w-full rounded-md border border-gray-300 px-3 py-2 text-sm" value={newFormatName} onChange={(event) => setNewFormatName(event.target.value)} />
            </label>
            <label>
              <span className="text-xs font-medium text-gray-500">Филиал</span>
              <select className="mt-1 w-full rounded-md border border-gray-300 px-3 py-2 text-sm" value={newFormatBranch} onChange={(event) => setNewFormatBranch(event.target.value)}>
                {SUPPORTED_CITIES.map((item) => (
                  <option key={item} value={item}>{item}</option>
                ))}
              </select>
            </label>
            <label>
              <span className="text-xs font-medium text-gray-500">Предварительный код</span>
              <input className="mt-1 w-full rounded-md border border-gray-200 bg-gray-50 px-3 py-2 text-sm text-gray-600" value={previewGeneratedPriceFormatCode(newFormatType, newFormatBranch, '')} readOnly />
            </label>
            <label>
              <span className="text-xs font-medium text-gray-500">Правило ЦО</span>
              <select className="mt-1 w-full rounded-md border border-gray-300 px-3 py-2 text-sm" value={newFormatRule} onChange={(event) => setNewFormatRule(event.target.value)}>
                <option value="">Без правила</option>
                {pricingRules.map((rule) => (
                  <option key={rule.id} value={String(rule.id)}>{rule.name || rule.code}</option>
                ))}
              </select>
            </label>
          </div>
          <div className="mt-4 flex justify-end gap-2">
            <Button variant="outline" onClick={() => setShowCreateFormat(false)}>Отмена</Button>
            <Button onClick={createPriceFormat} disabled={isLoading || !newFormatName.trim() || !newFormatBranch.trim() || !newFormatType} className="bg-blue-600 hover:bg-blue-700">
              Создать ценовой формат
            </Button>
          </div>
        </section>
      ) : null}

      <section className="status-cards">
        <StatusCard label="Ценовых форматов" value={branchFormats.length} tone="blue" />
        <StatusCard label="Последних прайсов" value={priceLists.length} tone="slate" />
        <StatusCard label="Назначенных ПЛК" value={assignedSources.length} tone={assignedSources.length ? 'green' : 'amber'} />
        <StatusCard label="Справочники" value={`${freshReferences}/${referenceRows.length}`} hint={staleReferences ? 'есть устаревшие' : 'актуальны'} tone={staleReferences ? 'amber' : 'green'} />
      </section>

      <section className="dashboard-card dashboard-wide">
        <div className="card-title-row">
          <h3>Ценовые форматы филиала</h3>
          <span className="muted-count">{branchFormats.length} шт.</span>
        </div>
        <CompactTable
          empty="Для выбранного филиала пока нет ценовых форматов"
          columns={['Код', 'Наименование', 'Тип', 'SAP', 'Филиал', 'Правило ЦО', 'Статус', 'Последнее формирование', 'Активация', 'Пользователь', 'Данные', '']}
          rows={formatRows.map((row) => [
            <button key={row.code} type="button" className="table-link" onClick={() => {
              const next = branchFormats.find((item) => item.code === row.code);
              if (next) onFormatChange(next);
            }}>{row.code}</button>,
            row.name,
            row.priceListType || '—',
            row.sapBranchCode ? `${row.sapBranchCode}${row.sequenceNumber ? ` / ${String(row.sequenceNumber).padStart(3, '0')}` : ''}` : '—',
            row.branch || '—',
            row.pricingRule,
            <span key={`${row.code}-status`} className="status-pill ok">{row.status}</span>,
            row.lastGeneratedAt || '—',
            row.lastActivationDate || '—',
            row.user || '—',
            <span key={`${row.code}-data`} className={`status-pill ${freshnessClassName(row.dataStatus)}`}>{statusLabel(row.dataStatus)}</span>,
            <div key={`${row.code}-actions`} className="flex items-center gap-1">
              <Button variant="ghost" size="sm" onClick={() => openBasicEditModal(row.code)} title="Редактировать">
                <Pencil className="h-4 w-4" />
              </Button>
              <Button variant="ghost" size="sm" onClick={() => openPriceFormatSettings(row.code)} title="Открыть паспорт">
                <Settings className="h-4 w-4" />
              </Button>
              <Button variant="ghost" size="sm" onClick={() => void deletePriceFormat(row)} title="Удалить" className="text-red-600 hover:text-red-700">
                <Trash2 className="h-4 w-4" />
              </Button>
            </div>,
          ])}
        />
      </section>

      <section className="dashboard-grid">
        <section className="dashboard-card">
          <div className="card-title-row">
            <h3>Последние сформированные прайс-листы</h3>
            <Button variant="ghost" size="sm" onClick={() => onNavigate('pricelists')}>Все прайсы</Button>
          </div>
          <CompactTable
            empty="Для выбранного филиала пока нет сформированных прайс-листов"
            columns={['Номер', 'Дата формирования', 'Активация', 'Пользователь', 'Статус', '']}
            rows={priceLists.map((row) => [
              row.number || '—',
              row.date || '—',
              row.activationDate || '—',
              row.user || '—',
              row.status || '—',
              <Button key={row.number} variant="outline" size="sm" onClick={() => onNavigate('pricelists')}>Открыть</Button>,
            ])}
          />
        </section>

        <section className="dashboard-card quick-actions-card">
          <h3>Быстрые действия</h3>
          <div className="quick-actions">
            <Button onClick={() => onNavigate('pricing-workflow')} className="bg-blue-600 hover:bg-blue-700">
              <Calculator className="mr-2 h-4 w-4" />
              Сформировать прайс-лист
            </Button>
            <Button variant="outline" onClick={() => onNavigate('competitors')}>
              <ClipboardList className="mr-2 h-4 w-4" />
              Перейти в назначение ПЛК
            </Button>
            <Button variant="outline" onClick={() => onNavigate('references')}>
              <BookOpen className="mr-2 h-4 w-4" />
              Перейти в справочники
            </Button>
            <Button variant="outline" onClick={() => onNavigate('competitor-domain')}>
              <Users className="mr-2 h-4 w-4" />
              Перейти в конкуренты
            </Button>
            <Button variant="outline" onClick={() => onNavigate('pricelists')} disabled={!latestPriceList}>
              <FileText className="mr-2 h-4 w-4" />
              Открыть последний прайс
            </Button>
          </div>
        </section>
      </section>

      <section className="dashboard-card dashboard-wide">
        <div className="card-title-row">
          <h3>Назначенные ПЛК</h3>
          <Button variant="ghost" size="sm" onClick={() => onNavigate('competitors')}>Настроить</Button>
        </div>
        <CompactTable
          empty="Нет назначенных ПЛК"
          columns={['Источник', 'Регион', 'Конкурент', 'Клиент / логин', 'Коэффициент', 'Дата прайса', 'Последняя проверка', 'Последняя замена данных', 'Статус проверки']}
          rows={assignedSources.map((row) => {
            return [
              row.sourceName || row.name || '—',
              row.branchName || row.region || '—',
              row.competitorName || row.supplier || '—',
              row.accountLogin || row.accountId || '—',
              row.coefficient ?? '—',
              formatLocalDate(competitorPriceDate(row)),
              formatLocalDateTime(competitorLastSuccessfulCheck(row)),
              formatLocalDateTime(competitorLastDataReplacement(row)),
              <span key={row.id || row.sourceName} className={`status-pill ${competitorFreshnessClassName(row)}`}>{competitorFreshnessLabel(row)}</span>,
            ];
          })}
        />
      </section>

      <section className="dashboard-card dashboard-wide">
        <div className="card-title-row">
          <h3>Справочники</h3>
          <Button variant="ghost" size="sm" onClick={() => onNavigate('references')}>Открыть</Button>
        </div>
        <CompactTable
          empty="Нет данных по справочникам для выбранного филиала"
          columns={['Справочник', 'Последнее обновление', 'Строк', 'Статус']}
          rows={referenceRows.map((row) => [
            row.label,
            row.updatedAt ? fmtDate(row.updatedAt) : '—',
            row.rowsCount.toLocaleString('ru-RU'),
            <span key={row.code} className={`status-pill ${freshnessClassName(row.status)}`}>{statusLabel(row.status)}</span>,
          ])}
        />
      </section>

      <Dialog open={Boolean(editingFormat)} onOpenChange={closeBasicEditModal}>
        <DialogContent className="max-w-lg">
          <DialogHeader>
            <DialogTitle>Редактирование ЦФ</DialogTitle>
          </DialogHeader>
          {editingFormat ? (
            <div className="space-y-4">
              <label className="block">
                <span className="text-xs font-medium text-gray-500">Название</span>
                <input
                  className="mt-1 w-full rounded-md border border-gray-300 px-3 py-2 text-sm"
                  value={editingFormatName}
                  onChange={(event) => setEditingFormatName(event.target.value)}
                />
              </label>
              <div className="grid grid-cols-1 gap-3 text-sm sm:grid-cols-2">
                <div><span className="text-gray-500">Код</span><div className="font-medium">{editingFormat.code}</div></div>
                <div><span className="text-gray-500">Тип</span><div className="font-medium">{editingFormat.priceListType || '—'}</div></div>
                <div><span className="text-gray-500">Филиал</span><div className="font-medium">{editingFormat.branch || '—'}</div></div>
                <div><span className="text-gray-500">SAP-код</span><div className="font-medium">{editingFormat.sapBranchCode || '—'}</div></div>
                <div><span className="text-gray-500">Номер</span><div className="font-medium">{editingFormat.sequenceNumber ?? '—'}</div></div>
              </div>
              <label className="flex items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  checked={editingFormatRepairCode}
                  onChange={(event) => setEditingFormatRepairCode(event.target.checked)}
                />
                <span>Исправить сгенерированный код ЦФ</span>
              </label>
              {editingFormatRepairCode ? (
                <div className="grid grid-cols-1 gap-3 rounded-md border border-amber-200 bg-amber-50 p-3 text-sm sm:grid-cols-3">
                  <label>
                    <span className="text-xs font-medium text-gray-500">Тип ПЛ</span>
                    <select className="mt-1 w-full rounded-md border border-gray-300 px-3 py-2 text-sm" value={editingFormatType} onChange={(event) => setEditingFormatType(event.target.value)}>
                      <option value="ИПЛ">ИПЛ</option>
                      <option value="ГПЛ">ГПЛ</option>
                    </select>
                  </label>
                  <label>
                    <span className="text-xs font-medium text-gray-500">Филиал</span>
                    <select className="mt-1 w-full rounded-md border border-gray-300 px-3 py-2 text-sm" value={editingFormatBranch} onChange={(event) => setEditingFormatBranch(event.target.value)}>
                      {SUPPORTED_CITIES.map((item) => (
                        <option key={item} value={item}>{item}</option>
                      ))}
                    </select>
                  </label>
                  <label>
                    <span className="text-xs font-medium text-gray-500">Номер</span>
                    <input
                      className="mt-1 w-full rounded-md border border-gray-300 px-3 py-2 text-sm"
                      inputMode="numeric"
                      min="1"
                      type="number"
                      value={editingFormatSequence}
                      onChange={(event) => setEditingFormatSequence(event.target.value)}
                    />
                  </label>
                  <div className="sm:col-span-3">
                    <span className="text-xs font-medium text-gray-500">Итоговый код будет собран автоматически</span>
                    <div className="mt-1 font-medium">{previewGeneratedPriceFormatCode(editingFormatType, editingFormatBranch, editingFormatSequence)}</div>
                  </div>
                </div>
              ) : null}
            </div>
          ) : null}
          <DialogFooter>
            <Button variant="outline" onClick={() => closeBasicEditModal(false)}>Отмена</Button>
            <Button onClick={() => void saveBasicEdit()} disabled={isLoading || !editingFormatName.trim() || (editingFormatRepairCode && !editingFormatSequence.trim())} className="bg-blue-600 hover:bg-blue-700">
              Сохранить
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

function buildDataStatus(referenceStatuses: any[], branch: string) {
  const important = ['stock', 'cost', 'rating_global', 'rating_local'];
  const rows = referenceStatuses.filter((row) => important.includes(row.dataType) && isSameBranch(row.branchName, branch));
  if (!rows.length) return 'missing';
  if (rows.some((row) => statusLabel(row.freshness || row.status) === 'ошибка')) return 'error';
  if (rows.every((row) => statusLabel(row.freshness || row.status) === 'актуально')) return 'fresh';
  return 'stale';
}

function StatusCard({ label, value, hint, tone }: { label: string; value: any; hint?: string; tone: 'blue' | 'green' | 'amber' | 'slate' }) {
  return (
    <div className={`status-card ${tone}`}>
      <span>{label}</span>
      <strong>{value}</strong>
      {hint ? <small>{hint}</small> : null}
    </div>
  );
}

function SettingsOverview({ onNavigate }: { onNavigate: (section: NavigationKey) => void }) {
  return (
    <div className="empty-state">
      <Settings className="h-8 w-8 text-blue-600" />
      <h3>Общие настройки</h3>
      <p>Раздел зарезервирован для общих параметров модуля. Настройки правил ЦО доступны в разделе “Ценообразование”.</p>
      <div className="flex flex-wrap justify-center gap-2">
        <Button onClick={() => onNavigate('pricing')} className="bg-blue-600 hover:bg-blue-700">Открыть ценообразование</Button>
        <Button variant="outline" onClick={() => onNavigate('competitor-domain')}>Источники конкурентов</Button>
      </div>
    </div>
  );
}

function CompactTable({ columns, rows, empty }: { columns: string[]; rows: any[][]; empty: string }) {
  return (
    <div className="compact-table-wrap">
      <table className="compact-table">
        <thead>
          <tr>{columns.map((column) => <th key={column}>{column}</th>)}</tr>
        </thead>
        <tbody>
          {rows.length ? rows.map((row, idx) => (
            <tr key={idx}>
              {row.map((cell, cellIdx) => <td key={cellIdx}>{cell}</td>)}
            </tr>
          )) : (
            <tr>
              <td colSpan={columns.length} className="compact-empty">{empty}</td>
            </tr>
          )}
        </tbody>
      </table>
    </div>
  );
}
