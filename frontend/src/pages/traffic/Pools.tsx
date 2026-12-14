import { confirmAction } from '../../shared/ui/Confirmations'
import { ButtonLink, ControlButton } from '../../shared/ui/controls'
import { useEffect, useRef, useState } from 'react'
import {
  Activity,
  ChevronRight,
  Download,
  Ellipsis,
  Globe,
  Pencil,
  Plus,
  RefreshCw,
  Server,
  Trash2,
} from 'lucide-react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import {
  trafficPath,
  type ProxyPool,
  type Deployment,
  type Certificates,
} from '../../entities/traffic/types'
import { ApiError } from '../../shared/api/client'
import { useResource } from '../../shared/api/model'
import { Busy, Empty, ErrorNotice, Panel, useCommand } from '../../shared/ui'
import { ResourceMetrics } from '../../shared/ui/Metrics'
import { PoolEditor } from './Editor'
import { ProxyOverview } from './Overview'
import { downloadConfig, YamlEditor } from './YamlEditor'
import './traffic.css'

const poolUrl = (id: string) => '/traffic/' + encodeURIComponent(id)

export function ProxyPoolsPage() {
  const [expandedPools, setExpandedPools] = useState<string[]>([])
  const session = useUnit($session)
  const canRead = allows(session, 'traffic.read', [])
  const canManage = allows(session, 'traffic.manage', [])
  const pools = useResource<ProxyPool[]>(canRead ? '/traffic/pools' : null, 5000)
  const navigate = useNavigate()
  const [creating, setCreating] = useState(false)
  return (
    <div className="proxy-page">
      <div className="proxy-page-header">
        <h1>Публичный прокси</h1>
        {canRead && canManage && (
          <ControlButton iconOnly className="btn primary" onClick={() => setCreating(true)}>
            <Plus size={16} /> Создать пул
          </ControlButton>
        )}
      </div>
      {!canRead ? (
        <Panel>
          <Empty>Для просмотра требуется traffic.read на уровне платформы.</Empty>
        </Panel>
      ) : (
        <>
          <ErrorNotice error={pools.error} retry={pools.reload} />
          {creating && canManage && (
            <PoolEditor
              path="/traffic/pools"
              onClose={() => setCreating(false)}
              onSaved={(value) => navigate(poolUrl(value.id))}
            />
          )}
          {pools.loading && !pools.data ? (
            <Busy />
          ) : (
            !pools.error &&
            (pools.data?.length ? (
              <div className="proxy-pool-grid">
                {pools.data.map((pool) => {
                  const domains = Array.from(
                    new Set(pool.spec.routes.map((route) => route.hostname)),
                  )
                  return (
                    <Link className="panel proxy-pool-card" to={poolUrl(pool.id)} key={pool.id}>
                      <div className="proxy-pool-title">
                        <Globe size={18} aria-hidden="true" />
                        <h2>{pool.spec.name}</h2>
                        <ChevronRight size={16} aria-hidden="true" />
                      </div>
                      <div className="proxy-pool-counts">
                        <span>
                          <Server size={14} aria-hidden="true" /> Узлы: {pool.spec.nodes.length}
                        </span>
                        <span>Маршруты: {pool.spec.routes.length}</span>
                        <span>
                          {pool.spec.nodes.length ? 'Версия ' + pool.revision : 'Удаляется'}
                        </span>
                      </div>
                      {domains.length > 0 && (
                        <p>
                          {domains
                            .slice(0, expandedPools.includes(pool.id) ? undefined : 2)
                            .map((domain) => (
                              <span className="proxy-domain" key={domain}>
                                {domain}
                              </span>
                            ))}
                          {domains.length > 2 && (
                            <button
                              type="button"
                              className="text-link proxy-more"
                              onClick={(event) => {
                                event.preventDefault()
                                event.stopPropagation()
                                setExpandedPools((ids) =>
                                  ids.includes(pool.id)
                                    ? ids.filter((id) => id !== pool.id)
                                    : [...ids, pool.id],
                                )
                              }}
                            >
                              {expandedPools.includes(pool.id)
                                ? 'Свернуть'
                                : 'Ещё ' + (domains.length - 2)}
                            </button>
                          )}
                        </p>
                      )}
                    </Link>
                  )
                })}
              </div>
            ) : (
              <Panel>
                <Empty>Пулы не настроены.</Empty>
              </Panel>
            ))
          )}
        </>
      )}
    </div>
  )
}

export function ProxyPoolPage() {
  const { poolId = '', section } = useParams()
  return <ProxyPoolDetail key={poolId} poolId={poolId} section={section} />
}

function ProxyPoolDetail({ poolId, section }: { poolId: string; section?: string }) {
  const navigate = useNavigate()
  const path = trafficPath(poolId)
  const root = poolUrl(poolId)
  const session = useUnit($session)
  const canRead = allows(session, 'traffic.read', [])
  const canManage = allows(session, 'traffic.manage', [])
  const canReadOperations = allows(session, 'vps.operations.read', [])
  const pool = useResource<ProxyPool>(canRead ? path : null, 5000)
  const deployments = useResource<Deployment[]>(
    canRead && !section ? path + '/deployments' : null,
    3000,
  )
  const certificates = useResource<Certificates>(
    canRead && !section ? path + '/certificates' : null,
    5000,
  )
  const cmd = useCommand()
  const menu = useRef<HTMLDetailsElement>(null)
  const [savedRevision, setSavedRevision] = useState<number>()
  const editing = section === 'edit'
  const metrics = section === 'metrics'

  useEffect(() => {
    if (pool.error instanceof ApiError && pool.error.status === 404)
      navigate('/traffic', { replace: true })
  }, [pool.error, navigate])

  if (!canRead)
    return (
      <Panel>
        <Empty>Требуется traffic.read на уровне платформы.</Empty>
      </Panel>
    )
  if (!pool.data)
    return (
      <>
        <ErrorNotice error={pool.error} retry={pool.reload} />
        {pool.loading && <Busy />}
      </>
    )

  const current = pool.data
  const deleting = !current.spec.nodes.length
  const hasApplied =
    !!savedRevision &&
    !!deployments.data?.length &&
    deployments.data.filter((item) => item.enabled).length > 0 &&
    deployments.data.every((item) =>
      item.enabled ? item.appliedRevision === savedRevision : item.status === 'succeeded',
    )
  const closeMenu = () => menu.current?.removeAttribute('open')
  const retry = async () => {
    closeMenu()
    await cmd.run(path + '/reconcile', { method: 'POST' })
    deployments.reload()
  }
  const remove = async () => {
    closeMenu()
    if (
      !(await confirmAction(
        'Остановить публичные прокси и удалить пул? Убедитесь, что DNS уже переключён.',
      ))
    )
      return
    if (await cmd.run(path, { method: 'DELETE', body: { revision: current.revision } })) {
      setSavedRevision(undefined)
      void pool.reload()
      deployments.reload()
    }
  }
  return (
    <div className="proxy-page">
      <nav className="proxy-breadcrumb" aria-label="Путь к пулу">
        {editing ? <span>Публичный прокси</span> : <Link to="/traffic">Публичный прокси</Link>}
        <ChevronRight size={14} aria-hidden="true" />
        {metrics ? <Link to={root}>{current.spec.name}</Link> : <span>{current.spec.name}</span>}
        {section && (
          <>
            <ChevronRight size={14} aria-hidden="true" />
            <span aria-current="page">{editing ? 'Редактирование' : 'Метрики'}</span>
          </>
        )}
      </nav>
      <div className="proxy-page-header">
        <div>
          <h1>
            {editing ? 'Редактирование пула' : metrics ? 'Метрики прокси' : current.spec.name}
          </h1>
          {!section && <span className="secondary">Версия {current.revision}</span>}
        </div>
        {!section && (
          <div className="row-actions">
            {canManage && !deleting && (
              <ButtonLink iconOnly className="btn primary" to={root + '/edit'}>
                <Pencil size={15} /> Редактировать
              </ButtonLink>
            )}
            <details className="proxy-menu" ref={menu}>
              <summary className="btn" aria-label="Действия пула">
                <Ellipsis size={18} aria-hidden="true" />
              </summary>
              <div className="proxy-menu-items">
                <Link to={root + '/metrics'}>
                  <Activity size={15} /> Метрики
                </Link>
                <ControlButton
                  type="button"
                  onClick={() => {
                    closeMenu()
                    downloadConfig(current, 'yaml')
                  }}
                >
                  <Download size={15} /> Скачать YAML
                </ControlButton>
                <ControlButton
                  type="button"
                  onClick={() => {
                    closeMenu()
                    downloadConfig(current, 'json')
                  }}
                >
                  <Download size={15} /> Скачать JSON
                </ControlButton>
                {canManage && !deleting && (
                  <>
                    <ControlButton type="button" disabled={cmd.busy} onClick={() => void retry()}>
                      <RefreshCw size={15} /> Повторить применение
                    </ControlButton>
                    <ControlButton
                      className="proxy-inline-error"
                      type="button"
                      disabled={cmd.busy}
                      onClick={() => void remove()}
                    >
                      <Trash2 size={15} /> Удалить пул
                    </ControlButton>
                  </>
                )}
              </div>
            </details>
          </div>
        )}
      </div>
      <ErrorNotice error={pool.error} retry={pool.reload} />
      {editing ? (
        canManage && !deleting ? (
          <YamlEditor
            pool={current}
            path={path}
            reload={pool.reload}
            onClose={() => navigate(root, { replace: true })}
            onSaved={(updated) => {
              setSavedRevision(updated.revision)
              void pool.reload()
              navigate(root, { replace: true })
            }}
          />
        ) : (
          <Panel>
            <Empty>
              Редактирование недоступно.{' '}
              <Link className="text-link" to={root}>
                Вернуться к пулу
              </Link>
            </Empty>
          </Panel>
        )
      ) : metrics ? (
        <ResourceMetrics path={path + '/prometheus-metrics'} />
      ) : section ? (
        <Panel>
          <Empty>
            <Link to={root}>Перейти к пулу</Link>
          </Empty>
        </Panel>
      ) : (
        <>
          <ErrorNotice error={deployments.error} retry={deployments.reload} />
          <ErrorNotice error={certificates.error} retry={certificates.reload} />
          <ErrorNotice error={cmd.error} />
          {deleting && (
            <div className="notice" role="status">
              Пул удаляется. Платформа ждёт подтверждения остановки от каждого узла.
            </div>
          )}
          {savedRevision && current.revision <= savedRevision && (
            <div className="notice" role="status">
              Версия {savedRevision} сохранена.{' '}
              {hasApplied
                ? 'Узлы подтвердили применение.'
                : 'Статусы применения отображаются по узлам.'}
            </div>
          )}
          <ProxyOverview
            spec={current.spec}
            deployments={deployments.data ?? []}
            certificates={certificates.data}
            canManage={canManage}
            canReadOperations={canReadOperations}
            retryBusy={cmd.busy}
            deploymentLoading={deployments.loading && !deployments.data}
            certificateLoading={certificates.loading && !certificates.data}
            onRetry={() => void retry()}
            onCertificates={async () => {
              await cmd.run(path + '/certificates', { method: 'POST' })
              certificates.reload()
            }}
          />
        </>
      )}
    </div>
  )
}
