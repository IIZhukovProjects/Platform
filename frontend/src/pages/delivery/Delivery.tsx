import { useState } from 'react'
import { ButtonLink, ControlInput } from '../../shared/ui/controls'
import { ChevronRight } from 'lucide-react'
import { Link, Navigate, useParams, useSearchParams } from 'react-router-dom'
import { catalogPath, type Application, type Project } from '../../entities/catalog/types'
import { environmentDeploymentLink, projectDeploymentLink } from '../../entities/delivery/types'
import { ApiError } from '../../shared/api/client'
import { useResource } from '../../shared/api/model'
import { Busy, Empty, ErrorNotice, Heading, Panel } from '../../shared/ui'
import { DeliveryBoard } from '../../widgets/delivery/Board'
import { DeliveryOperationDetail } from '../../widgets/delivery/Operation'
import { DeliveryWorkspace } from '../../widgets/delivery/Workspace'

export function DeploymentsPage() {
  const [search] = useSearchParams()
  const project = search.get('project')
  const application = search.get('application')
  const environment = search.get('environment')
  const view = search.get('view')
  const section = view === 'builds' || view === 'settings' || view === 'history' ? view : undefined

  if (project && application && environment)
    return (
      <Navigate
        to={environmentDeploymentLink(project, application, environment, section)}
        replace
      />
    )
  if (application)
    return (
      <Navigate to={catalogPath('applications', application) + '/delivery?' + search} replace />
    )
  if (project) return <Navigate to={projectDeploymentLink(project)} replace />
  return <AllDeployments />
}

function AllDeployments() {
  const projects = useResource<Project[]>('/projects')
  const [query, setQuery] = useState('')
  return (
    <>
      <Heading title="Деплои" />
      <div className="filters">
        <ControlInput
          type="search"
          aria-label="Поиск проектов"
          placeholder="Найти проект"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
        />
      </div>
      <ErrorNotice error={projects.error} retry={projects.reload} />
      {projects.data ? (
        <DeliveryBoard projects={projects.data} filter={query} />
      ) : (
        projects.loading && <Busy />
      )}
    </>
  )
}

export function ProjectDeploymentsPage() {
  const { projectId = '' } = useParams()
  const path = catalogPath('projects', projectId)
  const project = useResource<Project>(path)
  return (
    <>
      <nav className="delivery-breadcrumb" aria-label="Путь к деплоям">
        <Link to="/deployments">Деплои</Link>
        <ChevronRight size={13} aria-hidden="true" />
        <span aria-current="page">{project.data?.name ?? 'Проект'}</span>
      </nav>
      <Heading
        title={project.data?.name ?? 'Деплои проекта'}
        actions={
          <ButtonLink className="btn" to={path}>
            К проекту
          </ButtonLink>
        }
      />
      <ErrorNotice error={project.error} retry={project.reload} />
      {project.data ? (
        <DeliveryBoard projects={[project.data]} projectView />
      ) : (
        project.loading && <Busy />
      )}
    </>
  )
}

export function EnvironmentDeploymentPage() {
  const { projectId = '', applicationId = '', environmentId = '', section } = useParams()
  const project = useResource<Project>(catalogPath('projects', projectId))
  const application = useResource<Application>(catalogPath('applications', applicationId))
  const projectForbidden = project.error instanceof ApiError && project.error.status === 403
  return (
    <>
      <ErrorNotice error={application.error} retry={application.reload} />
      {application.data?.projectId === projectId ? (
        <>
          {!projectForbidden && <ErrorNotice error={project.error} retry={project.reload} />}
          <DeliveryWorkspace
            key={applicationId}
            application={application.data}
            environmentId={environmentId}
            section={section}
            projectName={project.data?.name}
            projectLoading={project.loading && !project.data}
          />
        </>
      ) : application.loading ? (
        <Busy page />
      ) : (
        !application.error && (
          <Panel>
            <Empty>Приложение недоступно в этом проекте.</Empty>
          </Panel>
        )
      )}
    </>
  )
}

export function DeploymentOperationPage() {
  const { applicationId = '', operationId = '' } = useParams()
  return (
    <DeliveryOperationDetail
      key={applicationId + ':' + operationId}
      applicationId={applicationId}
      operationId={operationId}
    />
  )
}
