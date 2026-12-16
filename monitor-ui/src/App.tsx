import { lazy, Suspense, useEffect } from 'react';
import { BrowserRouter, Navigate, Route, Routes, useLocation, useNavigate } from 'react-router-dom';
import { Loader2 } from 'lucide-react';
import { I18nProvider, useI18n } from './i18n';
import { AppProvider, useApp } from './context/AppContext';
import { AppShell } from './components/AppShell';
import { ToastViewport } from './components/ToastViewport';
import { AuthPage } from './pages/AuthPage';
import { DashboardPage } from './pages/DashboardPage';
import { AddPaperPage } from './pages/AddPaperPage';
import { TrayPopoverPage } from './pages/TrayPopoverPage';

const PaperDetailPage = lazy(() =>
  import('./pages/PaperDetailPage').then((mod) => ({ default: mod.PaperDetailPage })),
);
const SchedulesPage = lazy(() =>
  import('./pages/SchedulesPage').then((mod) => ({ default: mod.SchedulesPage })),
);
const SettingsPage = lazy(() =>
  import('./pages/SettingsPage').then((mod) => ({ default: mod.SettingsPage })),
);

function RouteLoadingFallback() {
  const { t } = useI18n();
  return (
    <div className="boot-screen">
      <Loader2 size={20} className="spin" aria-hidden="true" />
      <span>{t('common.loadingPage')}</span>
    </div>
  );
}

function AppRoutes() {
  const { session, bootLoading } = useApp();
  const { t } = useI18n();
  const location = useLocation();
  const navigate = useNavigate();
  const isTrayRoute = location.pathname === '/tray';

  // Handle cross-window navigation requests dispatched by the Tauri Menu Bar popover.
  useEffect(() => {
    if (isTrayRoute) return;
    const onDesktopNavigate = (ev: Event) => {
      const detail = (ev as CustomEvent<{ route?: string }>).detail;
      const route = typeof detail?.route === 'string' ? detail.route.trim() : '';
      if (route.startsWith('/') && !route.startsWith('//')) {
        navigate(route);
      }
    };
    window.addEventListener('orm-navigate', onDesktopNavigate);
    return () => window.removeEventListener('orm-navigate', onDesktopNavigate);
  }, [isTrayRoute, navigate]);

  // Scroll cleanly to top on primary route navigation (ignoring query-tab changes).
  useEffect(() => {
    if (isTrayRoute) return;
    if (typeof window.scrollTo === 'function') {
      window.scrollTo({ top: 0, behavior: 'auto' });
    }
  }, [isTrayRoute, location.pathname]);

  if (bootLoading) {
    if (isTrayRoute) {
      return (
        <div className="tray-frame">
          <section className="tray-card">
            <div className="tray-loading">
              <Loader2 size={18} className="spin" aria-hidden="true" />
              <span>{t('common.connecting')}</span>
            </div>
          </section>
        </div>
      );
    }
    return (
      <div className="boot-screen">
        <Loader2 size={22} className="spin" aria-hidden="true" />
        <span>{t('common.connecting')}</span>
      </div>
    );
  }

  if (!session?.authenticated) {
    return <AuthPage />;
  }

  if (isTrayRoute) {
    return <TrayPopoverPage />;
  }

  return (
    <AppShell>
      <Suspense fallback={<RouteLoadingFallback />}>
        <div key={location.pathname} className="page-transition">
          <Routes>
            <Route path="/" element={<DashboardPage />} />
            <Route path="/add" element={<AddPaperPage />} />
            <Route path="/papers/:pid" element={<PaperDetailPage />} />
            <Route path="/schedules" element={<SchedulesPage />} />
            <Route path="/settings" element={<SettingsPage />} />
            {/* Backward-compatible legacy bookmarks */}
            <Route path="/notifications" element={<Navigate to="/settings?tab=notifications" replace />} />
            <Route path="/accounts" element={<Navigate to="/settings?tab=accounts" replace />} />
            <Route path="*" element={<Navigate to="/" replace />} />
          </Routes>
        </div>
      </Suspense>
    </AppShell>
  );
}

export function App() {
  return (
    <I18nProvider>
      <BrowserRouter>
        <AppProvider>
          <AppRoutes />
          <ToastViewport />
        </AppProvider>
      </BrowserRouter>
    </I18nProvider>
  );
}
