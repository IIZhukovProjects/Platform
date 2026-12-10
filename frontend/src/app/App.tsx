import { ControlButton } from '../shared/ui/controls'
import { Confirmations } from '../shared/ui/Confirmations'
import { Component, Suspense, lazy, useEffect, type ReactNode } from 'react'
import { BrowserRouter, Routes, Route, Navigate, Outlet, useLocation, Link } from 'react-router-dom'
import { useUnit } from 'effector-react'
import { $session, $initialized, bootstrapFx } from '../entities/session/model'
import { AuthPage } from '../pages/identity/Auth'
import { Busy, Heading, Panel, ErrorNotice, FormValidation, Notifications } from '../shared/ui'
import { createStore } from 'effector'
import { ApiError } from '../shared/api/client'

// Route code is requested only after the route matches; login stays small.
const NotificationCenter = lazy(() =>
  import('../widgets/notifications/NotificationCenter').then((page) => ({
    default: page.NotificationCenter,
  })),
)
const ServicePage = lazy(() =>
  import('../pages/catalog/Service').then((page) => ({ default: page.ServicePage })),
)
const DeploymentsPage = lazy(() =>
  import('../pages/delivery/Delivery').then((page) => ({ default: page.DeploymentsPage })),
)
const DeploymentOperationPage = lazy(() =>
  import('../pages/delivery/Delivery').then((page) => ({ default: page.DeploymentOperationPage })),
)
const ProjectDeploymentsPage = lazy(() =>
  import('../pages/delivery/Delivery').then((page) => ({ default: page.ProjectDeploymentsPage })),
)
const EnvironmentDeploymentPage = lazy(() =>
  import('../pages/delivery/Delivery').then((page) => ({
    default: page.EnvironmentDeploymentPage,
  })),
)
const DocumentationListPage = lazy(() =>
  import('../pages/documentation/Documentation').then((page) => ({
    default: page.DocumentationListPage,
  })),
)
const DocumentationReaderPage = lazy(() =>
  import('../pages/documentation/Documentation').then((page) => ({
    default: page.DocumentationReaderPage,
  })),
)
const ConfigListPage = lazy(() =>
  import('../pages/configs/Configs').then((page) => ({ default: page.ConfigListPage })),
)
const ConfigPage = lazy(() =>
  import('../pages/configs/Configs').then((page) => ({ default: page.ConfigPage })),
)
const Shell = lazy(() => import('../widgets/shell/Shell').then((page) => ({ default: page.Shell })))
const ProjectsPage = lazy(() =>
  import('../pages/catalog/Projects').then((page) => ({ default: page.ProjectsPage })),
)
const ProjectPage = lazy(() =>
  import('../pages/catalog/Projects').then((page) => ({ default: page.ProjectPage })),
)
const ApplicationsRedirect = lazy(() =>
  import('../pages/catalog/Projects').then((page) => ({ default: page.ApplicationsRedirect })),
)
const SecretsPage = lazy(() =>
  import('../pages/secrets/Secrets').then((page) => ({ default: page.SecretsPage })),
)
const SecretPage = lazy(() =>
  import('../pages/secrets/Secrets').then((page) => ({ default: page.SecretPage })),
)
const NewSecretPage = lazy(() =>
  import('../pages/secrets/Secrets').then((page) => ({ default: page.NewSecretPage })),
)
const DataPage = lazy(() =>
  import('../pages/data/Data').then((page) => ({ default: page.DataPage })),
)
const DataClusterPage = lazy(() =>
  import('../pages/data/Data').then((page) => ({ default: page.DataClusterPage })),
)
const NewClusterPage = lazy(() =>
  import('../pages/data/ClusterSetup').then((page) => ({ default: page.NewClusterPage })),
)
const DataResourcePage = lazy(() =>
  import('../pages/data/ResourcePage').then((page) => ({ default: page.DataResourcePage })),
)
const TargetsPage = lazy(() =>
  import('../pages/data/Targets').then((page) => ({ default: page.TargetsPage })),
)
const ZonesPage = lazy(() =>
  import('../pages/observability/Zones').then((page) => ({ default: page.ZonesPage })),
)
const ZonePage = lazy(() =>
  import('../pages/observability/Zones').then((page) => ({ default: page.ZonePage })),
)
const ObservabilityOverview = lazy(() =>
  import('../pages/observability/Overview').then((page) => ({
    default: page.ObservabilityOverview,
  })),
)
const ProjectMonitorPage = lazy(() =>
  import('../pages/observability/Project').then((page) => ({ default: page.ProjectMonitorPage })),
)
const ApplicationPage = lazy(() =>
  import('../pages/catalog/Application').then((page) => ({ default: page.ApplicationPage })),
)
const ProfilePage = lazy(() =>
  import('../pages/identity/Profile').then((page) => ({ default: page.ProfilePage })),
)
const AccessPage = lazy(() =>
  import('../pages/identity/Access').then((page) => ({ default: page.AccessPage })),
)
const OIDCClientsPage = lazy(() =>
  import('../pages/identity/OIDCClients').then((page) => ({ default: page.OIDCClientsPage })),
)
const VpsListPage = lazy(() =>
  import('../pages/vps/List').then((page) => ({ default: page.VpsListPage })),
)
const AddVpsPage = lazy(() =>
  import('../pages/vps/List').then((page) => ({ default: page.AddVpsPage })),
)
const OverviewPage = lazy(() =>
  import('../pages/overview/Overview').then((page) => ({ default: page.OverviewPage })),
)
const VpsDetailPage = lazy(() =>
  import('../pages/vps/Detail').then((page) => ({ default: page.VpsDetailPage })),
)
const OperationsPage = lazy(() =>
  import('../pages/operations/Operations').then((page) => ({ default: page.OperationsPage })),
)
const OperationPage = lazy(() =>
  import('../pages/operations/Operations').then((page) => ({ default: page.OperationPage })),
)

const ProxyPoolsPage = lazy(() =>
  import('../pages/traffic/Pools').then((page) => ({ default: page.ProxyPoolsPage })),
)
const ProxyPoolPage = lazy(() =>
  import('../pages/traffic/Pools').then((page) => ({ default: page.ProxyPoolPage })),
)

const route = (page: ReactNode) => <Suspense fallback={<Busy page />}>{page}</Suspense>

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
      if (!document.hidden && $session.getState() && !bootstrapFx.pending.getState())
        void bootstrapFx().catch(() => {})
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
          <Suspense fallback={<Busy page />}>
            <Routes>
              <Route path="/login" element={<AuthPage />} />
              <Route path="/invite" element={<AuthPage invite />} />
              <Route element={<Protected />}>
                <Route element={<Shell notificationCenter={<NotificationCenter />} />}>
                  <Route index element={route(<OverviewPage />)} />
                  <Route path="projects" element={route(<ProjectsPage />)} />
                  <Route path="projects/:projectId" element={route(<ProjectPage />)} />
                  <Route path="projects/:projectId/:tab" element={route(<ProjectPage />)} />
                  <Route path="applications" element={route(<ApplicationsRedirect />)} />
                  <Route
                    path="applications/:applicationId/services/:serviceId/:section?"
                    element={route(<ServicePage />)}
                  />
                  <Route path="applications/:applicationId" element={route(<ApplicationPage />)} />
                  <Route
                    path="applications/:applicationId/:tab"
                    element={route(<ApplicationPage />)}
                  />
                  <Route path="vps" element={route(<VpsListPage />)} />
                  <Route path="vps/new" element={route(<AddVpsPage />)} />
                  <Route path="vps/:id" element={route(<VpsDetailPage />)} />
                  <Route path="vps/:id/:tab" element={route(<VpsDetailPage />)} />
                  <Route path="profile/:view?" element={route(<ProfilePage />)} />
                  <Route path="oidc-clients" element={route(<OIDCClientsPage />)} />
                  <Route
                    path="users/:id"
                    element={route(<AccessPage key="user-detail" section="users" />)}
                  />
                  {(['users', 'invitations', 'roles', 'memberships'] as const).map((section) => (
                    <Route
                      path={section}
                      key={section}
                      element={route(<AccessPage key={section} section={section} />)}
                    />
                  ))}
                  <Route path="documentation" element={route(<DocumentationListPage />)} />
                  <Route
                    path="documentation/:sourceId/:section?"
                    element={route(<DocumentationReaderPage />)}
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
                  <Route path="observability" element={route(<ObservabilityOverview />)} />
                  <Route path="observability/zones" element={route(<ZonesPage />)} />
                  <Route
                    path="projects/:projectId/observability/:section?"
                    element={route(<ProjectMonitorPage />)}
                  />
                  <Route path="observability/:zoneId" element={route(<ZonePage />)} />
                  <Route path="observability/:zoneId/:tab" element={route(<ZonePage />)} />
                  <Route path="data" element={route(<DataPage />)} />
                  <Route path="data/new" element={route(<NewClusterPage />)} />
                  <Route path="data/targets" element={route(<TargetsPage />)} />
                  <Route path="data/:id" element={route(<DataClusterPage />)} />
                  <Route path="data/:id/:tab" element={route(<DataClusterPage />)} />
                  <Route
                    path="data/:id/resources/:resourceId/:view?"
                    element={route(<DataResourcePage />)}
                  />
                  <Route path="configurations" element={route(<ConfigListPage />)} />
                  <Route path="configurations/:id/:view?" element={route(<ConfigPage />)} />
                  <Route path="secrets" element={route(<SecretsPage />)} />
                  <Route path="secrets/new" element={route(<NewSecretPage />)} />
                  <Route path="secrets/:id" element={route(<SecretPage />)} />
                  <Route path="secrets/:id/:tab" element={route(<SecretPage />)} />
                  <Route path="operations" element={route(<OperationsPage />)} />
                  <Route path="operations/:id" element={route(<OperationPage />)} />
                  <Route path="deployments" element={route(<DeploymentsPage />)} />
                  <Route
                    path="projects/:projectId/deployments"
                    element={route(<ProjectDeploymentsPage />)}
                  />
                  <Route
                    path="projects/:projectId/deployments/:applicationId/:environmentId/:section?"
                    element={route(<EnvironmentDeploymentPage />)}
                  />
                  <Route
                    path="deployments/:applicationId/operations/:operationId"
                    element={route(<DeploymentOperationPage />)}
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
          </Suspense>
        </BrowserRouter>
      </Boundary>
    </>
  )
}
