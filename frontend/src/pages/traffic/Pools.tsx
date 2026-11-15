import { ResourceMetrics } from '../../shared/ui/Metrics'
import { useEffect, useState } from 'react'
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
import { validateImportSize } from '../../entities/traffic/import'
import { useResource } from '../../shared/api/model'
import {
  Heading,
  Panel,
  Table,
  Status,
  Busy,
  Empty,
  ErrorNotice,
  Field,
  Submit,
  useCommand,
} from '../../shared/ui'
import { PoolEditor } from './Editor'

export function ProxyPoolsPage() {
  const session = useUnit($session),
    canRead = allows(session, 'traffic.read', []),
    canManage = allows(session, 'traffic.manage', []),
    pools = useResource<ProxyPool[]>(canRead ? '/traffic/pools' : null, 5000),
    navigate = useNavigate()
  const [creating, setCreating] = useState(false)
  if (!canRead)
    return (
      <>
        <Heading title="Публичный прокси" />
        <Panel>
          <Empty>Для просмотра требуется traffic.read на уровне платформы.</Empty>
        </Panel>
      </>
    )
  return (
    <>
      <Heading
        title="Публичный прокси"
        subtitle="Входящие HTTP/HTTPS-запросы, домены и балансировка реплик"
        actions={
          canManage && (
            <button className="btn primary" onClick={() => setCreating(true)}>
              Создать пул
            </button>
          )
        }
      />
      <ErrorNotice error={pools.error} retry={pools.reload} />
      {creating && canManage && (
        <PoolEditor
          path="/traffic/pools"
          onClose={() => setCreating(false)}
          onSaved={(value) => navigate('/traffic/' + encodeURIComponent(value.id))}
        />
      )}
      <Panel title="Пулы nginx">
        {pools.loading && !pools.data ? (
          <Busy />
        ) : (
          <Table
            heads={['Название', 'VPS', 'Маршруты', 'Версия']}
            rows={(pools.data ?? []).map((p) => [
              <Link className="text-link" to={'/traffic/' + encodeURIComponent(p.id)}>
                {p.spec.name}
              </Link>,
              p.spec.nodes.length,
              p.spec.routes.length,
              p.revision,
            ])}
          />
        )}
      </Panel>
    </>
  )
}
export function ProxyPoolPage() {
  const { poolId = '' } = useParams()
  return <ProxyPoolDetail key={poolId} poolId={poolId} />
}

function ProxyPoolDetail({ poolId }: { poolId: string }) {
  const navigate = useNavigate(),
    path = trafficPath(poolId),
    session = useUnit($session),
    canRead = allows(session, 'traffic.read', []),
    canManage = allows(session, 'traffic.manage', []),
    pool = useResource<ProxyPool>(canRead ? path : null, 5000),
    deployments = useResource<Deployment[]>(canRead ? path + '/deployments' : null, 3000),
    certificates = useResource<Certificates>(canRead ? path + '/certificates' : null, 5000),
    cmd = useCommand()
  const [draft, setDraft] = useState<ProxyPool | null>(null),
    [content, setContent] = useState(''),
    [importRevision, setImportRevision] = useState<number | null>(null),
    [importError, setImportError] = useState<string | null>(null)
  const deleting = !!pool.data && !pool.data.spec.nodes.length
  useEffect(() => {
    if (pool.error instanceof ApiError && pool.error.status === 404)
      navigate('/traffic', { replace: true })
  }, [pool.error, navigate])
  const setImport = (value: string) => {
    setContent(value)
    setImportRevision((revision) => revision ?? pool.data?.revision ?? null)
    setImportError(null)
  }
  if (!canRead)
    return (
      <Panel>
        <Empty>Требуется traffic.read.</Empty>
      </Panel>
    )
  if (!pool.data)
    return (
      <>
        <ErrorNotice error={pool.error} retry={pool.reload} />
        {pool.loading && <Busy />}
      </>
    )
  const p = pool.data
  const exportConfig = () => {
    const url = URL.createObjectURL(
      new Blob([JSON.stringify(p.spec, null, 2)], { type: 'application/json' }),
    )
    const a = document.createElement('a')
    a.href = url
    a.download = p.id + '.json'
    a.click()
    URL.revokeObjectURL(url)
  }
  return (
    <>
      <Heading
        title={p.spec.name}
        subtitle={'Публичный прокси · версия ' + p.revision}
        actions={
          <>
            <button className="btn" onClick={exportConfig}>
              Экспорт JSON
            </button>
            {canManage && !deleting && (
              <>
                <button
                  className="btn"
                  onClick={() => setDraft((value) => (value ? null : structuredClone(p)))}
                >
                  Настроить
                </button>
                <button
                  className="btn"
                  disabled={cmd.busy}
                  onClick={async () => {
                    await cmd.run(path + '/reconcile', { method: 'POST' })
                    deployments.reload()
                  }}
                >
                  Повторить применение
                </button>
              </>
            )}
          </>
        }
      />
      <ErrorNotice error={pool.error || deployments.error || certificates.error || cmd.error} />
      <ResourceMetrics path={path + '/prometheus-metrics'} />
      {draft && canManage && !deleting && draft.revision !== p.revision && (
        <div className="notice" role="alert">
          На сервере появилась версия {p.revision}. Черновик сохранён; перед отправкой сверьте
          изменения.
          <button
            className="btn"
            onClick={() => {
              if (window.confirm('Заменить несохранённый черновик актуальной конфигурацией?'))
                setDraft(structuredClone(p))
            }}
          >
            Загрузить новую версию
          </button>
        </div>
      )}
      {draft && canManage && !deleting && (
        <PoolEditor
          key={draft.revision}
          initial={draft.spec}
          path={path}
          revision={draft.revision}
          onClose={() => setDraft(null)}
          onSaved={() => {
            setDraft(null)
            pool.reload()
            deployments.reload()
          }}
        />
      )}
      {deleting && (
        <div className="notice" role="status">
          Пул удаляется. Остановка подтверждается отдельно на каждой VPS; при ошибке повторите
          применение.
          {canManage && (
            <button
              className="btn"
              disabled={cmd.busy}
              onClick={() => void cmd.run(path + '/reconcile', { method: 'POST' })}
            >
              Повторить остановку
            </button>
          )}
        </div>
      )}
      <Panel title="Узлы и применение">
        <Table
          heads={['VPS', 'Внешний IP', 'Нужная / применённая версия', 'Статус', 'Операция']}
          rows={(deployments.data ?? []).map((d) => [
            d.vpsId,
            p.spec.nodes.find((n) => n.vpsId === d.vpsId)?.bindAddress ?? 'Удаляется',
            `${d.desiredRevision} / ${d.appliedRevision ?? '—'}`,
            <>
              <Status value={d.status} />
              <span className="secondary">
                nginx:{' '}
                {(
                  {
                    running: 'Работает',
                    stopped: 'Остановлен',
                    absent: 'Отсутствует',
                    degraded: 'Частично доступен',
                    unavailable: 'Недоступен',
                    unknown: 'Неизвестно',
                    stale: 'Устаревшее наблюдение',
                  } as Record<string, string>
                )[d.runtimeStatus] ?? d.runtimeStatus}
                {d.checkedAt
                  ? ' · ' + new Date(d.checkedAt * 1000).toLocaleTimeString()
                  : ' · ещё не проверен'}
              </span>
              {d.runtimeError && <span>{d.runtimeError}</span>}
              {d.error && <span>{d.error}</span>}
            </>,
            <Link className="text-link" to={'/operations/' + encodeURIComponent(d.operationId)}>
              Открыть
            </Link>,
          ])}
        />
        <p className="subtitle">
          Настройте A-записи у DNS-провайдера на публичные адреса узлов. Несколько записей DNS не
          гарантируют быстрое переключение при отказе VPS.
        </p>
      </Panel>
      <Panel title="Маршруты">
        <Table
          heads={['Домен', 'Путь', 'Сервис / окружение', 'Протокол']}
          rows={p.spec.routes.map((r) => {
            const b = p.spec.backends.find((b) => b.id === r.backendPoolId)
            return [
              r.hostname,
              r.pathPrefix,
              `${b?.serviceId ?? '—'} / ${b?.environmentId ?? '—'}`,
              r.tls === 'automatic' ? 'HTTPS' : 'HTTP',
            ]
          })}
        />
      </Panel>
      <Panel title="Реплики">
        <Table
          heads={['Сервис', 'VPS', 'Порт', 'Вес', 'Состояние']}
          rows={p.spec.backends.flatMap((b) =>
            b.replicas.map((r) => [b.serviceId, r.vpsId, r.port, r.weight, r.state]),
          )}
        />
      </Panel>
      <Panel
        title="Сертификаты"
        action={
          canManage && (
            <button
              className="btn"
              disabled={cmd.busy || !p.spec.routes.some((r) => r.tls === 'automatic')}
              onClick={async () => {
                await cmd.run(path + '/certificates', { method: 'POST' })
                certificates.reload()
              }}
            >
              Выпустить / продлить
            </button>
          )
        }
      >
        <Table
          heads={['Домен', 'Срок действия', 'Статус']}
          rows={(certificates.data?.domains ?? []).map((c) => [
            c.hostname,
            c.expiresAt ? new Date(c.expiresAt * 1000).toLocaleString() : 'Ожидает выпуска',
            <span className={'badge ' + (c.status === 'pending' ? 'blue' : '')}>
              <i className="dot" />
              {c.status === 'pending'
                ? 'Ожидает выпуска'
                : c.status === 'ready'
                  ? 'Действует'
                  : c.status}
            </span>,
          ])}
        />
        {certificates.data?.operationId && (
          <p>
            <Link
              className="text-link"
              to={'/operations/' + encodeURIComponent(certificates.data.operationId)}
            >
              Операция выпуска
            </Link>{' '}
            · {certificates.data.status}
            {certificates.data.error && ' · ' + certificates.data.error}
          </p>
        )}
      </Panel>
      {canManage && !deleting && (
        <Panel title="Импорт YAML / JSON">
          <form
            className="form"
            onSubmit={async (e) => {
              e.preventDefault()
              const error = validateImportSize(content)
              if (error) {
                setImportError(error)
                return
              }
              if (
                await cmd.run(path + '/import', {
                  method: 'POST',
                  body: { revision: importRevision, content },
                })
              ) {
                setContent('')
                setImportRevision(null)
                pool.reload()
                deployments.reload()
              }
            }}
          >
            <Field label="Файл конфигурации">
              <input
                type="file"
                accept=".json,.yaml,.yml"
                onChange={async (e) => {
                  const file = e.target.files?.[0]
                  if (!file) return
                  if (file.size > 524288) {
                    setImportError('Размер файла превышает 512 КиБ')
                    e.target.value = ''
                    return
                  }
                  try {
                    setImportRevision((revision) => revision ?? p.revision)
                    setImport(await file.text())
                  } catch {
                    setImportError('Не удалось прочитать файл')
                  }
                }}
              />
            </Field>
            <Field label="Конфигурация пула">
              <textarea
                rows={12}
                required
                value={content}
                onChange={(e) => setImport(e.target.value)}
              />
            </Field>
            {importError && (
              <p className="notice error-notice" role="alert">
                {importError}
              </p>
            )}
            {importRevision !== null && importRevision !== p.revision && (
              <div className="notice" role="alert">
                Конфигурация изменилась на сервере. Скачайте актуальный JSON и сверьте изменения.
                <button
                  type="button"
                  className="btn"
                  onClick={() => {
                    setContent('')
                    setImportRevision(null)
                    setImportError(null)
                  }}
                >
                  Сбросить импорт
                </button>
              </div>
            )}
            <Submit
              busy={cmd.busy}
              disabled={!!importError || importRevision === null || importRevision !== p.revision}
            >
              Импортировать и применить
            </Submit>
          </form>
        </Panel>
      )}
      {canManage && !deleting && (
        <Panel title="Удаление пула">
          <p className="subtitle">
            Публичные прокси будут остановлены. Приложения и приватный ingress продолжат работать.
            Перед удалением перенесите DNS на другой пул.
          </p>
          <button
            className="btn danger"
            disabled={cmd.busy || !p.spec.nodes.length}
            onClick={async () => {
              if (window.confirm('Остановить публичные прокси и удалить пул?')) {
                const result = await cmd.run(path, {
                  method: 'DELETE',
                  body: { revision: p.revision },
                })
                if (result) {
                  setDraft(null)
                  pool.reload()
                  deployments.reload()
                }
              }
            }}
          >
            Удалить пул
          </button>
        </Panel>
      )}
    </>
  )
}
