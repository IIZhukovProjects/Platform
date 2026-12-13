import {
  ControlButton,
  ControlInput,
  ControlSelect,
  ControlTextarea,
} from '../../shared/ui/controls'
import {
  projectObservabilityPath,
  type AlertRule,
  type ProjectMonitoringSummary,
} from '../../entities/observability/types'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import { confirmAction } from '../../shared/ui/Confirmations'
import { useEffect, useState } from 'react'
import { Link, useLocation, useSearchParams } from 'react-router-dom'
import { request } from '../../shared/api/client'
import { useResource } from '../../shared/api/model'
import {
  Busy,
  CommandFeedback,
  Empty,
  ErrorNotice,
  Field,
  Panel,
  Submit,
  Table,
  formData,
  useCommand,
} from '../../shared/ui'

type TelegramChat = {
  available: boolean
  connected: boolean
  botUsername: string | null
  mode?: 'legacy' | 'alertmanager'
  configured?: boolean
  paused?: boolean
  enabled?: boolean
}
type AlertSubscription = TelegramChat & { subscribed: boolean; releasesEnabled?: boolean }
const symbols: Record<string, string> = { gt: '>', gte: '≥', lt: '<', lte: '≤' }
const alertStates = { normal: 'Норма', pending: 'Ожидает', firing: 'Сработал' }
const evaluation = {
  waiting: 'Ожидает проверки',
  ok: 'Проверено',
  error: 'Ошибка PromQL',
  'no-data': 'Нет данных',
}

export function ProjectAlerts({
  root,
  projectId,
  manage,
  receive,
}: {
  root: string
  projectId: string
  manage: boolean
  receive: boolean
}) {
  const rules = useResource<AlertRule[]>(root, 15000)
  const [editing, setEditing] = useState<AlertRule | 'new' | null>(null)
  const [removing, setRemoving] = useState<AlertRule | null>(null)
  const remove = useCommand()
  const { hash } = useLocation()
  const highlighted = rules.data?.find((rule) => hash === '#alert-' + rule.id)?.id
  useEffect(() => {
    if (!highlighted) return
    const frame = requestAnimationFrame(() =>
      document.getElementById('alert-' + highlighted)?.scrollIntoView({ block: 'nearest' }),
    )
    return () => cancelAnimationFrame(frame)
  }, [highlighted])
  return (
    <Panel
      title="Алерты по метрикам"
      action={
        manage && (
          <ControlButton className="btn primary" type="button" onClick={() => setEditing('new')}>
            Добавить правило
          </ControlButton>
        )
      }
    >
      {receive && (
        <p className="padded">
          <Link
            className="text-link"
            to={'/profile/telegram?projectId=' + encodeURIComponent(projectId)}
          >
            Настроить уведомления в Telegram
          </Link>
        </p>
      )}
      <ErrorNotice error={rules.error} retry={rules.reload} />
      {rules.loading && !rules.data ? (
        <Busy />
      ) : rules.data?.length ? (
        <Table
          heads={['Правило', 'Условие', 'Состояние', 'Последнее значение', '']}
          rows={rules.data.map((rule) => [
            <span
              className={
                'obs-alert-anchor' + (rule.id === highlighted ? ' obs-alert-selected' : '')
              }
              id={'alert-' + rule.id}
            >
              {rule.name}
            </span>,
            `${symbols[rule.comparison]} ${rule.threshold} · ${rule.forSeconds} с`,
            rule.enabled ? (
              <>
                {alertStates[rule.state]}
                <span className="secondary">{evaluation[rule.evaluation]}</span>
              </>
            ) : (
              'Отключено'
            ),
            rule.value ?? '—',
            manage && (
              <div className="row-actions">
                <ControlButton className="btn" type="button" onClick={() => setEditing(rule)}>
                  Изменить
                </ControlButton>
                <ControlButton
                  className="btn"
                  type="button"
                  onClick={() => {
                    remove.reset()
                    setRemoving(rule)
                  }}
                >
                  Удалить
                </ControlButton>
              </div>
            ),
          ])}
        />
      ) : (
        !rules.error && <Empty>Правил пока нет.</Empty>
      )}
      {removing && (
        <div className="form">
          <p>Удалить правило «{removing.name}»?</p>
          <div className="row-actions">
            <ControlButton
              className="btn danger"
              type="button"
              disabled={remove.busy}
              onClick={async () => {
                if (
                  await remove.run(
                    `${root}/rules/${encodeURIComponent(removing.id)}?revision=${removing.revision}`,
                    { method: 'DELETE' },
                  )
                )
                  setRemoving(null)
              }}
            >
              Удалить правило
            </ControlButton>
            <ControlButton className="btn" type="button" onClick={() => setRemoving(null)}>
              Отмена
            </ControlButton>
          </div>
          <CommandFeedback command={remove} />
        </div>
      )}
      {editing && (
        <RuleForm
          key={editing === 'new' ? 'new' : editing.id}
          root={root}
          rule={editing === 'new' ? undefined : editing}
          onClose={() => setEditing(null)}
        />
      )}
    </Panel>
  )
}

function RuleForm({
  root,
  rule,
  onClose,
}: {
  root: string
  rule?: AlertRule
  onClose: () => void
}) {
  const save = useCommand()
  return (
    <form
      className="form"
      onSubmit={async (event) => {
        const data = formData(event)
        const path = rule
          ? `${root}/rules/${encodeURIComponent(rule.id)}?revision=${rule.revision}`
          : root
        if (
          await save.run(path, {
            method: rule ? 'PUT' : 'POST',
            body: {
              name: data.name,
              query: data.query,
              comparison: data.comparison,
              threshold: Number(data.threshold),
              forSeconds: Number(data.forSeconds),
              intervalSeconds: Number(data.intervalSeconds),
              enabled: data.enabled === 'on',
            },
          })
        )
          onClose()
      }}
    >
      <Field label="Название">
        <ControlInput name="name" required maxLength={120} defaultValue={rule?.name} />
      </Field>
      <Field label="PromQL" hint="Порог проверяется по любому числовому ряду результата.">
        <ControlTextarea
          name="query"
          required
          maxLength={4096}
          spellCheck={false}
          rows={3}
          defaultValue={rule?.query}
          placeholder='sum(rate(http_server_request_duration_count{http_response_status_code=~"5.."}[5m]))'
        />
      </Field>
      <div className="obs-columns">
        <Field label="Сравнение">
          <ControlSelect name="comparison" defaultValue={rule?.comparison ?? 'gt'}>
            {Object.entries(symbols).map(([key, label]) => (
              <option key={key} value={key}>
                {label}
              </option>
            ))}
          </ControlSelect>
        </Field>
        <Field label="Порог">
          <ControlInput
            name="threshold"
            type="number"
            step="any"
            required
            defaultValue={rule?.threshold}
          />
        </Field>
        <Field label="Длительность условия, с">
          <ControlInput
            name="forSeconds"
            type="number"
            min={0}
            max={86400}
            required
            defaultValue={rule?.forSeconds ?? 120}
          />
        </Field>
        <Field label="Интервал проверки, с">
          <ControlInput
            name="intervalSeconds"
            type="number"
            min={30}
            max={3600}
            required
            defaultValue={rule?.intervalSeconds ?? 60}
          />
        </Field>
      </div>
      <ControlInput
        name="enabled"
        type="checkbox"
        defaultChecked={rule?.enabled ?? true}
        className="check-field"
      >
        Правило включено
      </ControlInput>
      <ErrorNotice error={save.error} />
      <div className="row-actions">
        <Submit busy={save.busy}>Сохранить правило</Submit>
        <ControlButton className="btn" type="button" onClick={onClose}>
          Отмена
        </ControlButton>
      </div>
    </form>
  )
}

const telegramChannel = '/observability/alert-channels/telegram'
type Channel = {
  mode: 'alertmanager' | 'legacy'
  configured: boolean
  revision: number
  pending: boolean
  enabled: boolean
  botUsername: string | null
  error: string | null
  usesProxy: boolean
}

export function AlertTelegramChannel() {
  const [poll, setPoll] = useState(30000)
  const config = useResource<Channel>(telegramChannel, poll)
  const toggle = useCommand()
  const [updated, setUpdated] = useState<Channel | null>(null)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const channel = updated ?? config.data
  const retryApply = channel?.mode === 'alertmanager' && !!channel.error
  const nextEnabled =
    channel && (retryApply || channel.pending ? channel.enabled : !channel.enabled)
  useEffect(() => setUpdated(null), [config.data])
  useEffect(() => setPoll(channel?.pending ? 2000 : 30000), [channel?.pending])
  return (
    <Panel title="Telegram для алертов">
      <ErrorNotice error={config.error} retry={config.reload} />
      {config.loading && !channel && <Busy />}
      {channel && (
        <div className="padded">
          <p role="status" aria-live="polite">
            {!channel.configured
              ? 'Telegram-уведомления не настроены.'
              : channel.pending
                ? channel.enabled
                  ? 'Применяется включение уведомлений…'
                  : 'Применяется приостановка уведомлений…'
                : retryApply
                  ? 'Не удалось применить изменение. Нажмите кнопку, чтобы повторить.'
                  : channel.enabled
                    ? 'Telegram-уведомления включены.'
                    : 'Telegram-уведомления приостановлены.'}
          </p>
          <p className="secondary">Сбор метрик и проверка правил продолжаются.</p>
          {channel.botUsername && (
            <p>
              Бот @{channel.botUsername}
              {channel.usesProxy ? ' через прокси' : ''}
            </p>
          )}
          {channel.error && channel.mode === 'legacy' && (
            <p role="status">
              {channel.error === 'polling-conflict'
                ? 'Бот уже используется другим приложением или вебхуком.'
                : 'Не удалось опросить Telegram. Воркер повторит попытку.'}
            </p>
          )}
          {channel.configured && (
            <ControlButton
              className="btn"
              type="button"
              aria-busy={toggle.busy || channel.pending}
              disabled={toggle.busy || channel.pending || saving || config.loading}
              onClick={async () => {
                const result = (await toggle.run(telegramChannel + '/state', {
                  method: 'PUT',
                  body: { enabled: nextEnabled, revision: channel.revision },
                })) as Channel | undefined
                if (result) setUpdated(result)
              }}
            >
              {nextEnabled ? 'Включить уведомления' : 'Приостановить уведомления'}
            </ControlButton>
          )}
          <ErrorNotice error={toggle.error} retry={config.reload} widget={false} />
        </div>
      )}
      {channel?.mode === 'legacy' && (
        <form
          className="form"
          autoComplete="off"
          onSubmit={async (event) => {
            const form = event.currentTarget
            const data = formData(event)
            setSaving(true)
            setError(null)
            try {
              const result = await request<Channel>(telegramChannel, {
                method: 'PUT',
                body: { token: data.token.trim(), proxyUrl: data.proxyUrl.trim() || null },
              })
              setUpdated(result)
              form.reset()
              config.reload()
            } catch (failure) {
              setError(failure)
            } finally {
              setSaving(false)
            }
          }}
        >
          <Field
            label="Токен бота от BotFather"
            hint="Используйте бота, выделенного для уведомлений платформы."
          >
            <ControlInput
              name="token"
              type="password"
              required
              minLength={22}
              maxLength={141}
              autoComplete="off"
            />
          </Field>
          <Field
            label="Прокси Telegram"
            hint="Укажите HTTP CONNECT-прокси, если VPS не может обратиться к api.telegram.org."
          >
            <ControlInput
              name="proxyUrl"
              type="password"
              maxLength={1024}
              autoComplete="off"
              placeholder="http://proxy.example:3128"
            />
          </Field>
          <ErrorNotice error={error} />
          <Submit busy={toggle.busy || saving}>
            {channel.configured ? 'Обновить бота' : 'Подключить бота'}
          </Submit>
        </form>
      )}
    </Panel>
  )
}

export function AlertTelegramProfile() {
  const [link, setLink] = useState<{ url: string; expiresAt: number } | null>(null)
  const chat = useResource<TelegramChat>(
    '/me/alert-telegram',
    link && link.expiresAt * 1000 > Date.now() ? 2500 : 0,
  )
  const delivery = useCommand()
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<unknown>(null)
  useEffect(() => {
    if (!link || chat.data?.connected) return
    const timeout = window.setTimeout(
      () => setLink(null),
      Math.max(0, link.expiresAt * 1000 - Date.now()),
    )
    return () => window.clearTimeout(timeout)
  }, [link, chat.data?.connected])
  useEffect(() => {
    if (chat.data?.connected) setLink(null)
  }, [chat.data?.connected])

  async function connect() {
    setLoading(true)
    setError(null)
    try {
      const result = await request<{ url: string; expiresAt: number }>('/me/alert-telegram/link', {
        method: 'POST',
      })
      const url = new URL(result.url)
      if (url.origin !== 'https://t.me' || url.username || url.password)
        throw new Error('Сервер вернул недействительную ссылку на бота.')
      setLink(result)
    } catch (failure) {
      setError(failure)
    } finally {
      setLoading(false)
    }
  }

  return (
    <>
      <Panel title="Бот платформы">
        <div className="form">
          <ErrorNotice error={chat.error} retry={chat.reload} />
          <ErrorNotice error={error} />
          {chat.loading && !chat.data && <Busy />}
          {chat.data?.paused && <p className="notice">Доставка уведомлений приостановлена.</p>}
          {chat.data?.connected ? (
            <>
              <p>
                Уведомления {chat.data.enabled === false ? 'выключены' : 'включены'}
                {chat.data.botUsername ? ` · @${chat.data.botUsername}` : ''}.
              </p>
              <ControlButton
                className="btn"
                type="button"
                disabled={delivery.busy || chat.loading || Boolean(chat.error)}
                onClick={async () => {
                  if (chat.data?.mode === 'alertmanager') {
                    await delivery.run('/me/alert-telegram', {
                      method: 'PUT',
                      body: { enabled: chat.data.enabled === false },
                    })
                  } else {
                    if (!(await confirmAction('Отключить уведомления в Telegram?'))) return
                    if (await delivery.run('/me/alert-telegram', { method: 'DELETE' }))
                      setLink(null)
                  }
                }}
              >
                {chat.data.enabled === false ? 'Включить уведомления' : 'Отключить уведомления'}
              </ControlButton>
              <CommandFeedback command={delivery} />
            </>
          ) : chat.data?.available ? (
            <>
              {link && link.expiresAt * 1000 > Date.now() && (
                <p>
                  <a className="text-link" href={link.url} target="_blank" rel="noreferrer">
                    Открыть бота{chat.data.botUsername ? ` @${chat.data.botUsername}` : ''}
                  </a>
                  {' и нажать Start. Ссылка действует 10 минут.'}
                </p>
              )}
              <ControlButton
                className="btn primary"
                type="button"
                disabled={loading}
                onClick={connect}
              >
                {link ? 'Обновить ссылку' : 'Включить уведомления'}
              </ControlButton>
            </>
          ) : (
            chat.data && !chat.data.paused && <p>Подключение бота пока недоступно.</p>
          )}
        </div>
      </Panel>
      <TelegramProjectSettings connected={Boolean(chat.data?.connected)} />
    </>
  )
}

function TelegramProjectSettings({ connected }: { connected: boolean }) {
  const session = useUnit($session)
  const projects = useResource<ProjectMonitoringSummary[]>(
    allows(session, 'observability.alerts.receive') ? '/observability/projects' : null,
  )
  const [params, setParams] = useSearchParams()
  const projectId = params.get('projectId')
  const options = (projects.data ?? []).filter((project) =>
    allows(session, 'observability.alerts.receive', [project.projectId]),
  )
  const selected = projectId
    ? options.find((project) => project.projectId === projectId)
    : options[0]
  if (!projects.error && !projects.loading && !options.length) return null
  return (
    <Panel title="Настройки по проектам">
      <div className="form">
        <ErrorNotice error={projects.error} retry={projects.reload} />
        {projects.loading && !projects.data && <Busy />}
        {options.length > 0 && (
          <>
            <Field label="Проект">
              <ControlSelect
                value={selected?.projectId ?? ''}
                onChange={(event) =>
                  setParams({ projectId: event.target.value }, { replace: true })
                }
              >
                {!selected && (
                  <option value="" disabled>
                    Выберите проект
                  </option>
                )}
                {options.map((project) => (
                  <option key={project.projectId} value={project.projectId}>
                    {project.projectName}
                  </option>
                ))}
              </ControlSelect>
            </Field>
            {selected && (
              <TelegramProjectSubscription
                key={selected.projectId}
                projectId={selected.projectId}
                connected={connected}
              />
            )}
          </>
        )}
      </div>
    </Panel>
  )
}

function TelegramProjectSubscription({
  projectId,
  connected,
}: {
  projectId: string
  connected: boolean
}) {
  const path = projectObservabilityPath(projectId) + '/alerts/subscription'
  const session = useUnit($session)
  const subscription = useResource<AlertSubscription>(path)
  const save = useCommand()
  const canEnableAlerts =
    subscription.data?.mode !== 'alertmanager' || allows(session, 'observability.read', [projectId])
  return (
    <>
      <ErrorNotice error={subscription.error} retry={subscription.reload} />
      {subscription.loading && !subscription.data && <Busy />}
      {subscription.data && (
        <>
          <label className="check-field">
            <ControlInput
              type="checkbox"
              checked={subscription.data.subscribed}
              disabled={
                save.busy ||
                subscription.loading ||
                Boolean(subscription.error) ||
                ((!connected || !canEnableAlerts) && !subscription.data.subscribed)
              }
              onChange={(event) =>
                void save.run(path, { method: 'PUT', body: { enabled: event.target.checked } })
              }
            />
            Алерты
          </label>
          {typeof subscription.data.releasesEnabled === 'boolean' &&
            allows(session, 'application.read', [projectId]) && (
              <label className="check-field">
                <ControlInput
                  type="checkbox"
                  checked={subscription.data.releasesEnabled}
                  disabled={
                    save.busy ||
                    subscription.loading ||
                    Boolean(subscription.error) ||
                    (!connected && !subscription.data.releasesEnabled)
                  }
                  onChange={(event) =>
                    void save.run(path, {
                      method: 'PUT',
                      body: { releasesEnabled: event.target.checked },
                    })
                  }
                />
                Завершение релизов
              </label>
            )}
        </>
      )}
      <CommandFeedback command={save} />
    </>
  )
}
