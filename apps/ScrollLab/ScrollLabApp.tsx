import { useCallback } from 'react';
import { MemoryRouter, Navigate, Route, useLocation } from 'react-router-dom';
import { useAppNavigationHandler } from '@/os/hooks/useAppNavigationHandler';
import { manifest } from './manifest';
import { ActivityRouteHost } from '@/os/components/ActivityRouteHost';
import { useNav } from '@/os/navigation';
import { routes } from './routes';
import { ScrollLabListPage } from './pages/ScrollLabListPage';
import { ScrollLabDetailPage } from './pages/ScrollLabDetailPage';

function ScrollLabNavigationHandler() {
  const location = useLocation();
  const { back } = useNav();

  const handleBackPress = useCallback((): boolean => {
    if (location.pathname === '/') return false;
    back();
    return true;
  }, [back, location.pathname]);

  useAppNavigationHandler(manifest.id, { onBack: handleBackPress });
  return null;
}

function ScrollLabRoutes() {
  return (
    <>
      <ScrollLabNavigationHandler />
      <ActivityRouteHost>
        <Route path={routes.list.path} element={<ScrollLabListPage />} />
        <Route path={routes.item.path} element={<ScrollLabDetailPage />} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </ActivityRouteHost>
    </>
  );
}

export default function ScrollLabApp() {
  return (
    <MemoryRouter>
      <ScrollLabRoutes />
    </MemoryRouter>
  );
}
