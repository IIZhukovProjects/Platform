import { ControlButton } from '../shared/ui/controls'
import { NotificationCenter } from '../widgets/notifications/NotificationCenter'
import { ServicePage } from '../pages/catalog/Service'
import { Confirmations } from '../shared/ui/Confirmations'
import {
  DeploymentsPage,
  DeploymentOperationPage,
  ProjectDeploymentsPage,
  EnvironmentDeploymentPage,
} from '../pages/delivery/Delivery'
import {
  DocumentationListPage,
  DocumentationReaderPage,
} from '../pages/documentation/Documentation'
import { ConfigListPage, ConfigPage } from '../pages/configs/Configs'
import { Component, Suspense, lazy, useEffect, type ReactNode } from 'react'
import { BrowserRouter, Routes, Route, Navigate, Outlet, useLocation, Link } from 'react-router-dom'
import { useUnit } from 'effector-react'
import { $session, $initialized, bootstrapFx } from '../entities/session/model'
import { Shell } from '../widgets/shell/Shell'
import { ProjectsPage, ProjectPage, ApplicationsRedirect } from '../pages/catalog/Projects'
import { SecretsPage, SecretPage, NewSecretPage } from '../pages/secrets/Secrets'
import { DataPage, DataClusterPage } from '../pages/data/Data'
import { NewClusterPage } from '../pages/data/ClusterSetup'
import { DataResourcePage } from '../pages/data/ResourcePage'
import { TargetsPage } from '../pages/data/Targets'
import { ZonesPage, ZonePage } from '../pages/observability/Zones'
import { ObservabilityOverview } from '../pages/observability/Overview'
import { ProjectMonitorPage } from '../pages/observability/Project'
import { ApplicationPage } from '../pages/catalog/Application'
import { AuthPage } from '../pages/identity/Auth'
import { ProfilePage } from '../pages/identity/Profile'
import { AccessPage } from '../pages/identity/Access'
import { OIDCClientsPage } from '../pages/identity/OIDCClients'
import { VpsListPage, AddVpsPage } from '../pages/vps/List'
import { OverviewPage } from '../pages/overview/Overview'
import { VpsDetailPage } from '../pages/vps/Detail'
import { OperationsPage, OperationPage } from '../pages/operations/Operations'
import { Busy, Heading, Panel, ErrorNotice, FormValidation, Notifications } from '../shared/ui'
import { createStore } from 'effector'
import { ApiError } from '../shared/api/client'
const ProxyPoolsPage = lazy(() =>
  import('../pages/traffic/Pools').then((page) => ({ default: page.ProxyPoolsPage })),
)
const ProxyPoolPage = lazy(() =>
  import('../pages/traffic/Pools').then((page) => ({ default: page.ProxyPoolPage })),
)

const $bootstrapError = createStore<Error | null>(null)
  .on(bootstrapFx.failData, (_, e) =>
    e.name === 'AbortError' || (e instanceof ApiError && e.status === 401) ? null : e,
  )
  .on(bootstrapFx.done, () => null)
function Protected() {
  const session = useUnit($session),
    initialized = useUnit($initialized),
    error = useUnit($bootstrapError),
    location = useLocation()
  if (!initialized) return <Busy page />
  if (!session && error)
    return (
      <main className="platform-error-page">
        <section className="platform-error-content">
          <div className="platform-error-mark" aria-hidden="true">
            <i />
            <i />
            <i />
          </div>
          <span className="secondary">PLATFORM</span>
          <h1>Платформа временно недоступна</h1>
          <p>Не удалось связаться с сервером. Попробуйте обновить страницу через минуту.</p>
          <ControlButton className="btn primary" onClick={() => void bootstrapFx().catch(() => {})}>
            Попробовать снова
          </ControlButton>
        </section>
      </main>
    )
  return session ? (
    <Outlet />
  ) : (
    <Navigate replace to="/login" state={{ from: location.pathname + location.search }} />
  )
}
class Boundary extends Component<{ children: ReactNode }, { error: Error | null }> {
  state: { error: Error | null } = { error: null }
  static getDerivedStateFromError(error: Error) {
    return { error }
  }
  render() {
    return this.state.error ? (
      <main className="auth-page">
        <Panel title="Не удалось отобразить страницу">
          <div className="form">
            <p className="subtitle">Если ошибка повторяется, проверьте доступность API.</p>
            <ErrorNotice error={this.state.error} retry={() => window.location.reload()} />
          </div>
        </Panel>
      </main>
    ) : (
      this.props.children
    )
  }
}
export function App() {
  useEffect(() => {
    void bootstrapFx().catch(() => {})
    const refresh = () => {
      if (!document.hidden && $session.getState()) void bootstrapFx().catch(() => {})
    }
    const interval = setInterval(refresh, 30000)
    window.addEventListener('focus', refresh)
    return () => {
      clearInterval(interval)
      window.removeEventListener('focus', refresh)
    }
  }, [])
  return (
    <>
      <Notifications />
      <FormValidation />
      <Boundary>
        <BrowserRouter>
          <Confirmations />
          <Routes>
            <Route path="/login" element={<AuthPage />} />
            <Route path="/invite" element={<AuthPage invite />} />
            <Route element={<Protected />}>
              <Route element={<Shell notificationCenter={<NotificationCenter />} />}>
                <Route index element={<OverviewPage />} />
                <Route path="projects" element={<ProjectsPage />} />
                <Route path="projects/:projectId" element={<ProjectPage />} />
                <Route path="projects/:projectId/:tab" element={<ProjectPage />} />
                <Route path="applications" element={<ApplicationsRedirect />} />
                <Route
                  path="applications/:applicationId/services/:serviceId/:section?"
                  element={<ServicePage />}
                />
                <Route path="applications/:applicationId" element={<ApplicationPage />} />
                <Route path="applications/:applicationId/:tab" element={<ApplicationPage />} />
                <Route path="vps" element={<VpsListPage />} />
                <Route path="vps/new" element={<AddVpsPage />} />
                <Route path="vps/:id" element={<VpsDetailPage />} />
                <Route path="vps/:id/:tab" element={<VpsDetailPage />} />
                <Route path="profile/:view?" element={<ProfilePage />} />
                <Route path="oidc-clients" element={<OIDCClientsPage />} />
                <Route
                  path="users/:id"
                  element={<AccessPage key="user-detail" section="users" />}
                />
                {(['users', 'invitations', 'roles', 'memberships'] as const).map((section) => (
                  <Route
                    path={section}
                    key={section}
                    element={<AccessPage key={section} section={section} />}
                  />
                ))}
                <Route path="documentation" element={<DocumentationListPage />} />
                <Route
                  path="documentation/:sourceId/:section?"
                  element={<DocumentationReaderPage />}
                />
                <Route
                  path="traffic"
                  element={
                    <Suspense fallback={<Busy page />}>
                      <ProxyPoolsPage />
                    </Suspense>
                  }
                />
                <Route
                  path="traffic/:poolId/:section?"
                  element={
                    <Suspense fallback={<Busy page />}>
                      <ProxyPoolPage />
                    </Suspense>
                  }
                />
                <Route path="observability" element={<ObservabilityOverview />} />
                <Route path="observability/zones" element={<ZonesPage />} />
                <Route
                  path="projects/:projectId/observability/:section?"
                  element={<ProjectMonitorPage />}
                />
                <Route path="observability/:zoneId" element={<ZonePage />} />
                <Route path="observability/:zoneId/:tab" element={<ZonePage />} />
                <Route path="data" element={<DataPage />} />
                <Route path="data/new" element={<NewClusterPage />} />
                <Route path="data/targets" element={<TargetsPage />} />
                <Route path="data/:id" element={<DataClusterPage />} />
                <Route path="data/:id/:tab" element={<DataClusterPage />} />
                <Route
                  path="data/:id/resources/:resourceId/:view?"
                  element={<DataResourcePage />}
                />
                <Route path="configurations" element={<ConfigListPage />} />
                <Route path="configurations/:id/:view?" element={<ConfigPage />} />
                <Route path="secrets" element={<SecretsPage />} />
                <Route path="secrets/new" element={<NewSecretPage />} />
                <Route path="secrets/:id" element={<SecretPage />} />
                <Route path="secrets/:id/:tab" element={<SecretPage />} />
                <Route path="operations" element={<OperationsPage />} />
                <Route path="operations/:id" element={<OperationPage />} />
                <Route path="deployments" element={<DeploymentsPage />} />
                <Route
                  path="projects/:projectId/deployments"
                  element={<ProjectDeploymentsPage />}
                />
                <Route
                  path="projects/:projectId/deployments/:applicationId/:environmentId/:section?"
                  element={<EnvironmentDeploymentPage />}
                />
                <Route
                  path="deployments/:applicationId/operations/:operationId"
                  element={<DeploymentOperationPage />}
                />
                <Route
                  path="*"
                  element={
                    <>
                      <Heading title="Страница не найдена" />
                      <Link className="text-link" to="/">
                        На главную
                      </Link>
                    </>
                  }
                />
              </Route>
            </Route>
          </Routes>
        </BrowserRouter>
      </Boundary>
    </>
  )
}
