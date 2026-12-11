import { EditorDialog } from '../../shared/ui/EditorDialog'
import {
  ControlButton,
  ControlInput,
  ControlSelect,
  ControlTextarea,
} from '../../shared/ui/controls'
import { useId, useState } from 'react'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import { values, type Envelope, type Vps } from '../../shared/api/types'
import type { PoolSpec, Backend, ProxyHost } from '../../entities/traffic/types'
import type { Project, Application, Environment, Service } from '../../entities/catalog/types'
import { useResource } from '../../shared/api/model'
import { Field, Panel, ErrorNotice, Submit, useCommand } from '../../shared/ui'

import { RouteOptions } from './RouteOptions'
import { validateRouting } from '../../entities/traffic/options'

const defaultPage = {
  title: 'Приложение временно недоступно',
  message: 'Я уже работаю над этим. Попробуйте зайти чуть позже.',
}
const key = () => crypto.randomUUID().replaceAll('-', '')
const blank: PoolSpec = {
  name: '',
  acmeEmail: '',
  nodes: [],
  backends: [],
  routes: [],
}
export function PoolEditor({
  path,
  onSaved,
  onClose,
}: {
  path: string
  onSaved: (value: { id: string }) => void
  onClose: () => void
}) {
  const [spec, setSpec] = useState<PoolSpec>(() => structuredClone(blank)),
    cmd = useCommand()
  const routingError = validateRouting(spec)
  const query = useResource<ProxyHost[]>('/traffic/hosts', 15000),
    hosts = query.data ?? []
  const session = useUnit($session)
  const servers = useResource<Envelope<Vps>>(allows(session, 'vps.read') ? '/vps' : null)
  const publicIps = new Map(values(servers.data, 'vps').map((v) => [v.id, v.addresses]))
  const bindList = useId()
  const patch = (values: Partial<PoolSpec>) => setSpec((s) => ({ ...s, ...values }))
  return (
    <EditorDialog title="Новый публичный прокси" close={onClose} busy={cmd.busy}>
      <form
        className="form"
        onSubmit={async (e) => {
          e.preventDefault()
          if (routingError || cmd.busy) return
          const value = await cmd.run(path, {
            method: 'POST',
            body: spec,
          })
          if (value) onSaved(value)
        }}
      >
        <ErrorNotice error={query.error} retry={query.reload} />
        <ErrorNotice error={cmd.error} />
        <Field label="Название">
          <ControlInput
            name="name"
            required
            value={spec.name}
            maxLength={120}
            onChange={(e) => patch({ name: e.target.value })}
          />
        </Field>
        <Field label="Email для сертификатов Let's Encrypt">
          <ControlInput
            name="acmeEmail"
            type="email"
            required
            value={spec.acmeEmail}
            onChange={(e) => patch({ acmeEmail: e.target.value })}
          />
        </Field>
        <h3>Страница ошибки 502</h3>
        <p className="subtitle">
          Показывается при открытии главной страницы домена, если сервис вернул 502.
        </p>
        <ControlInput
          type="checkbox"
          checked={Boolean(spec.unavailablePage)}
          onChange={(e) => patch({ unavailablePage: e.target.checked ? defaultPage : null })}
          className="check-field"
        >
          Задать текст для этого пула
        </ControlInput>
        {spec.unavailablePage && (
          <>
            <Field label="Заголовок">
              <ControlInput
                data-field-path="spec.unavailablePage.title"
                required
                maxLength={120}
                value={spec.unavailablePage.title}
                onChange={(e) =>
                  patch({ unavailablePage: { ...spec.unavailablePage!, title: e.target.value } })
                }
              />
            </Field>
            <Field label="Сообщение">
              <ControlTextarea
                data-field-path="spec.unavailablePage.message"
                required
                maxLength={1000}
                value={spec.unavailablePage.message}
                onChange={(e) =>
                  patch({ unavailablePage: { ...spec.unavailablePage!, message: e.target.value } })
                }
              />
            </Field>
          </>
        )}
        <h3>Публичные узлы</h3>
        <p className="subtitle">
          Укажите адрес внешнего интерфейса VPS. Он должен отличаться от адреса приватного ingress.
          Для доменов создайте DNS-записи на публичные IP узлов.
        </p>
        {spec.nodes.map((node, index) => (
          <div className="form-grid" key={index}>
            <Field label="VPS">
              <ControlSelect
                required
                data-field-path={`spec.nodes.${index}.vpsId`}
                value={node.vpsId}
                onChange={(e) => {
                  const vpsId = e.target.value
                  patch({
                    nodes: spec.nodes.map((n, i) =>
                      i === index
                        ? {
                            ...n,
                            vpsId,
                            bindAddress: publicIps.get(vpsId)?.publicIpv4 ?? '',
                          }
                        : n,
                    ),
                  })
                }}
              >
                <option value="">Выберите VPS</option>
                {hosts.map((h) => (
                  <option key={h.id} value={h.id}>
                    {h.name}
                  </option>
                ))}
              </ControlSelect>
            </Field>
            <Field label="IP внешнего интерфейса">
              <ControlInput
                required
                data-field-path={`spec.nodes.${index}.bindAddress`}
                list={bindList + index}
                value={node.bindAddress}
                placeholder="203.0.113.10"
                onChange={(e) =>
                  patch({
                    nodes: spec.nodes.map((n, i) =>
                      i === index ? { ...n, bindAddress: e.target.value } : n,
                    ),
                  })
                }
              />
            </Field>
            <datalist id={bindList + index}>
              {publicIps.get(node.vpsId)?.publicIpv4 && (
                <option value={publicIps.get(node.vpsId)?.publicIpv4 ?? ''} />
              )}
            </datalist>
            <ControlButton
              type="button"
              className="btn"
              onClick={() => patch({ nodes: spec.nodes.filter((_, i) => i !== index) })}
            >
              Убрать узел
            </ControlButton>
          </div>
        ))}
        <ControlButton
          type="button"
          className="btn"
          onClick={() => patch({ nodes: [...spec.nodes, { vpsId: '', bindAddress: '' }] })}
        >
          Добавить VPS
        </ControlButton>
        <h3>Сервисы и реплики</h3>
        {spec.backends.map((backend, index) => (
          <BackendEditor
            key={backend.id}
            backend={backend}
            hosts={hosts}
            onChange={(b) =>
              patch({
                backends: spec.backends.map((v, i) => (i === index ? b : v)),
              })
            }
            onRemove={() =>
              patch({
                backends: spec.backends.filter((_, i) => i !== index),
                routes: spec.routes.filter((r) => r.backendPoolId !== backend.id),
              })
            }
          />
        ))}
        <ControlButton
          type="button"
          className="btn"
          onClick={() =>
            patch({
              backends: [
                ...spec.backends,
                {
                  id: key(),
                  projectId: '',
                  applicationId: '',
                  environmentId: '',
                  serviceId: '',
                  algorithm: 'round_robin',
                  replicas: [],
                },
              ],
            })
          }
        >
          Добавить сервис
        </ControlButton>
        <h3>Маршруты по доменам</h3>
        {spec.routes.map((route, index) => (
          <div className="form" key={route.id}>
            <Field label="Домен">
              <ControlInput
                required
                value={route.hostname}
                placeholder="api.example.com"
                onChange={(e) =>
                  patch({
                    routes: spec.routes.map((r, i) =>
                      i === index ? { ...r, hostname: e.target.value } : r,
                    ),
                  })
                }
              />
            </Field>
            <Field label="Префикс пути">
              <ControlInput
                required
                value={route.pathPrefix}
                onChange={(e) =>
                  patch({
                    routes: spec.routes.map((r, i) =>
                      i === index ? { ...r, pathPrefix: e.target.value } : r,
                    ),
                  })
                }
              />
            </Field>
            <Field label="Целевой сервис">
              <ControlSelect
                required
                value={route.backendPoolId}
                onChange={(e) =>
                  patch({
                    routes: spec.routes.map((r, i) =>
                      i === index ? { ...r, backendPoolId: e.target.value } : r,
                    ),
                  })
                }
              >
                <option value="">Выберите сервис</option>
                {spec.backends.map((b, i) => (
                  <option key={b.id} value={b.id}>
                    Сервис {i + 1} · {b.serviceId || 'не выбран'}
                  </option>
                ))}
              </ControlSelect>
            </Field>
            <Field label="HTTPS">
              <ControlSelect
                value={route.tls}
                onChange={(e) =>
                  patch({
                    routes: spec.routes.map((r, i) =>
                      i === index ? { ...r, tls: e.target.value as typeof r.tls } : r,
                    ),
                  })
                }
              >
                <option value="automatic">Автоматический сертификат и redirect с HTTP</option>
                <option value="disabled">Только HTTP</option>
              </ControlSelect>
            </Field>
            <RouteOptions
              route={route}
              onChange={(value) =>
                patch({ routes: spec.routes.map((entry, i) => (i === index ? value : entry)) })
              }
            />
            <ControlButton
              type="button"
              className="btn"
              onClick={() => patch({ routes: spec.routes.filter((_, i) => i !== index) })}
            >
              Удалить маршрут
            </ControlButton>
          </div>
        ))}
        <ControlButton
          type="button"
          className="btn"
          onClick={() =>
            patch({
              routes: [
                ...spec.routes,
                {
                  id: key(),
                  hostname: '',
                  pathPrefix: '/',
                  backendPoolId: spec.backends[0]?.id ?? '',
                  tls: 'automatic',
                },
              ],
            })
          }
        >
          Добавить маршрут
        </ControlButton>
        <p className="subtitle">
          Новая версия доставляется на все узлы. Пока сертификат не выпущен, HTTPS-маршрут
          возвращает 503 по HTTP; приватный ingress не изменяется.
        </p>
        {routingError && (
          <p role="alert" className="text-red">
            {routingError}
          </p>
        )}
        <Submit busy={cmd.busy} disabled={!spec.nodes.length || !!routingError}>
          Сохранить и применить
        </Submit>
      </form>
    </EditorDialog>
  )
}
function BackendEditor({
  backend: b,
  hosts,
  onChange,
  onRemove,
}: {
  backend: Backend
  hosts: ProxyHost[]
  onChange: (b: Backend) => void
  onRemove: () => void
}) {
  const projects = useResource<Project[]>('/projects'),
    apps = useResource<Application[]>(
      b.projectId ? '/projects/' + encodeURIComponent(b.projectId) + '/applications' : null,
    ),
    envs = useResource<Environment[]>(
      b.applicationId
        ? '/applications/' + encodeURIComponent(b.applicationId) + '/environments'
        : null,
    ),
    services = useResource<Service[]>(
      b.applicationId ? '/applications/' + encodeURIComponent(b.applicationId) + '/services' : null,
    )
  const patch = (value: Partial<Backend>) => onChange({ ...b, ...value })
  return (
    <Panel
      title="Целевой сервис"
      action={
        <ControlButton type="button" className="btn" onClick={onRemove}>
          Убрать сервис
        </ControlButton>
      }
    >
      <div className="form">
        <ErrorNotice error={projects.error || apps.error || envs.error || services.error} />
        <Field label="Проект">
          <ControlSelect
            required
            value={b.projectId}
            onChange={(e) =>
              patch({
                projectId: e.target.value,
                applicationId: '',
                environmentId: '',
                serviceId: '',
              })
            }
          >
            <option value="">Выберите проект</option>
            {projects.data?.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </ControlSelect>
        </Field>
        <Field label="Приложение">
          <ControlSelect
            required
            value={b.applicationId}
            onChange={(e) =>
              patch({
                applicationId: e.target.value,
                environmentId: '',
                serviceId: '',
              })
            }
          >
            <option value="">Выберите приложение</option>
            {apps.data?.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </ControlSelect>
        </Field>
        <Field label="Окружение">
          <ControlSelect
            required
            value={b.environmentId}
            onChange={(e) => patch({ environmentId: e.target.value })}
          >
            <option value="">Выберите окружение</option>
            {envs.data?.map((p) => (
              <option key={p.id} value={p.id}>
                {p.kind}
              </option>
            ))}
          </ControlSelect>
        </Field>
        <Field label="Сервис">
          <ControlSelect
            required
            value={b.serviceId}
            onChange={(e) => patch({ serviceId: e.target.value })}
          >
            <option value="">Выберите сервис</option>
            {services.data?.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </ControlSelect>
        </Field>
        <Field label="Балансировка">
          <ControlSelect
            value={b.algorithm}
            onChange={(e) => patch({ algorithm: e.target.value as Backend['algorithm'] })}
          >
            <option value="round_robin">Round robin</option>
            <option value="least_conn">Least connections</option>
          </ControlSelect>
        </Field>
        {b.replicas.map((replica, index) => (
          <div className="form-grid" key={replica.id}>
            <Field label="VPS реплики">
              <ControlSelect
                required
                value={replica.vpsId}
                onChange={(e) =>
                  patch({
                    replicas: b.replicas.map((r, i) =>
                      i === index ? { ...r, vpsId: e.target.value } : r,
                    ),
                  })
                }
              >
                <option value="">Выберите VPS</option>
                {hosts.map((h) => (
                  <option key={h.id} value={h.id}>
                    {h.name}
                  </option>
                ))}
              </ControlSelect>
            </Field>
            <Field label="Порт в WireGuard">
              <ControlInput
                type="number"
                required
                min={1}
                max={65535}
                value={replica.port}
                onChange={(e) =>
                  patch({
                    replicas: b.replicas.map((r, i) =>
                      i === index ? { ...r, port: Number(e.target.value) } : r,
                    ),
                  })
                }
              />
            </Field>
            <Field label="Вес">
              <ControlInput
                type="number"
                required
                min={1}
                max={100}
                value={replica.weight}
                onChange={(e) =>
                  patch({
                    replicas: b.replicas.map((r, i) =>
                      i === index ? { ...r, weight: Number(e.target.value) } : r,
                    ),
                  })
                }
              />
            </Field>
            <Field label="Состояние">
              <ControlSelect
                value={replica.state}
                onChange={(e) =>
                  patch({
                    replicas: b.replicas.map((r, i) =>
                      i === index ? { ...r, state: e.target.value as typeof r.state } : r,
                    ),
                  })
                }
              >
                <option value="ready">Принимает трафик</option>
                <option value="draining">Выводится из балансировки</option>
                <option value="disabled">Отключена</option>
              </ControlSelect>
            </Field>
            <Field
              label="Роль реплики"
              hint="Резерв принимает трафик, когда основные реплики недоступны."
            >
              <ControlSelect
                aria-label="Роль реплики"
                value={replica.backup ? 'backup' : 'primary'}
                onChange={(event) =>
                  patch({
                    replicas: b.replicas.map((r, i) =>
                      i === index ? { ...r, backup: event.target.value === 'backup' } : r,
                    ),
                  })
                }
              >
                <option value="primary">Основная</option>
                <option value="backup">Резервная</option>
              </ControlSelect>
            </Field>
            <ControlButton
              type="button"
              className="btn"
              onClick={() => patch({ replicas: b.replicas.filter((_, i) => i !== index) })}
            >
              Убрать реплику
            </ControlButton>
          </div>
        ))}
        <ControlButton
          type="button"
          className="btn"
          onClick={() =>
            patch({
              replicas: [
                ...b.replicas,
                { id: key(), vpsId: '', port: 8080, weight: 1, state: 'ready', backup: false },
              ],
            })
          }
        >
          Добавить реплику
        </ControlButton>
      </div>
    </Panel>
  )
}
