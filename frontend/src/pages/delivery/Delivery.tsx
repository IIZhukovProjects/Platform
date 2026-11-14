import { useParams, useSearchParams } from 'react-router-dom'
import { catalogPath, type Application, type Project } from '../../entities/catalog/types'
import { useResource } from '../../shared/api/model'
import { Busy, Empty, ErrorNotice, Field, Heading, Panel } from '../../shared/ui'
import { DeliveryWorkspace } from '../../widgets/delivery/Workspace'
import { DeliveryOperationDetail } from '../../widgets/delivery/Operation'

export function DeploymentsPage() {
  const projects = useResource<Project[]>('/projects')
  const [search, setSearch] = useSearchParams()
  const requestedProject = search.get('project')
  const project = requestedProject
    ? projects.data?.find((row) => row.id === requestedProject)
    : projects.data?.[0]
  const applications = useResource<Application[]>(
    project ? catalogPath('projects', project.id) + '/applications' : null,
  )
  const requestedApp = search.get('application')
  const application = requestedApp
    ? applications.data?.find((row) => row.id === requestedApp)
    : applications.data?.[0]
  return (
    <>
      <Heading title="Деплои" />
      <Panel>
        <div className="delivery-selectors delivery-picker">
          <Field label="Проект">
            <select
              value={project?.id ?? ''}
              disabled={!projects.data?.length}
              onChange={(e) => setSearch({ project: e.target.value })}
            >
              <option value="" disabled>
                Выберите проект
              </option>
              {projects.data?.map((row) => (
                <option key={row.id} value={row.id}>
                  {row.name}
                </option>
              ))}
            </select>
          </Field>
          <Field label="Приложение">
            <select
              value={application?.id ?? ''}
              disabled={!applications.data?.length}
              onChange={(e) => setSearch({ project: project!.id, application: e.target.value })}
            >
              <option value="" disabled>
                Выберите приложение
              </option>
              {applications.data?.map((row) => (
                <option key={row.id} value={row.id}>
                  {row.name}
                </option>
              ))}
            </select>
          </Field>
        </div>
      </Panel>
      <ErrorNotice error={projects.error} retry={projects.reload} />
      <ErrorNotice error={applications.error} retry={applications.reload} />
      {application ? (
        <DeliveryWorkspace key={application.id} application={application} />
      ) : projects.loading || applications.loading ? (
        <Busy />
      ) : (
        !projects.error &&
        !applications.error && (
          <Panel>
            <Empty>
              {projects.data?.length
                ? 'Выберите проект и приложение с доступом на чтение'
                : 'Нет доступных проектов'}
            </Empty>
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
