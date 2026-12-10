import {
  ControlButton,
  ControlInput,
  ControlSelect,
  ControlTextarea,
} from '../../shared/ui/controls'
import type { AlertRule } from '../../entities/observability/types'
import { useEffect, useState } from 'react'
import { Link, useLocation } from 'react-router-dom'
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

type TelegramChat = { available: boolean; connected: boolean; botUsername: string | null }
type AlertSubscription = TelegramChat & { subscribed: boolean }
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
  manage,
  receive,
}: {
  root: string
  manage: boolean
  receive: boolean
}) {
  const rules = useResource<AlertRule[]>(root, 15000)
  const subscription = useResource<AlertSubscription>(receive ? root + '/subscription' : null)
  const subscribe = useCommand()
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
        <div className="padded">
          <ErrorNotice error={subscription.error} retry={subscription.reload} />
          {subscription.data && (
            <>
              <p>
                {subscription.data.subscribed
                  ? 'Подписка на алерты проекта включена.'
                  : 'Подпишитесь, чтобы получать алерты этого проекта.'}
              </p>
              {!subscription.data.connected && (
                <p>
                  <Link className="text-link" to="/profile">
                    Подключить Telegram в профиле
                  </Link>
                </p>
              )}
              <ControlButton
                className="btn"
                type="button"
                disabled={
                  subscribe.busy || (!subscription.data.connected && !subscription.data.subscribed)
                }
                onClick={() =>
                  subscribe.run(root + '/subscription', {
                    method: 'PUT',
                    body: { enabled: !subscription.data?.subscribed },
                  })
                }
              >
                {subscription.data.subscribed ? 'Отписаться' : 'Подписаться'}
              </ControlButton>
            </>
          )}
          <CommandFeedback command={subscribe} />
        </div>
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
  const [link, setLink] = useState<string | null>(null)
  const chat = useResource<TelegramChat>('/me/alert-telegram', link ? 2500 : 0)
  const unlink = useCommand()
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<unknown>(null)
  return (
    <Panel title="Уведомления в Telegram">
      <div className="form">
        <ErrorNotice error={chat.error} retry={chat.reload} />
        <ErrorNotice error={error} />
        {chat.data &&
          (chat.data.connected ? (
            <>
              <p>Подключён @{chat.data.botUsername}. Подписки настраиваются в проектах.</p>
              <ControlButton
                className="btn"
                type="button"
                disabled={unlink.busy}
                onClick={() => {
                  setLink(null)
                  return unlink.run('/me/alert-telegram', { method: 'DELETE' })
                }}
              >
                Отключить уведомления
              </ControlButton>
              <CommandFeedback command={unlink} />
            </>
          ) : chat.data.available ? (
            <>
              <p>Откройте чат с ботом и нажмите Start. Ссылка действует 10 минут.</p>
              {link && (
                <a className="text-link" href={link} target="_blank" rel="noreferrer">
                  Открыть бота @{chat.data.botUsername}
                </a>
              )}
              <ControlButton
                className="btn"
                type="button"
                disabled={loading}
                onClick={async () => {
                  setLoading(true)
                  setError(null)
                  try {
                    const result = await request<{ url: string }>('/me/alert-telegram/link', {
                      method: 'POST',
                    })
                    setLink(result.url)
                  } catch (failure) {
                    setError(failure)
                  } finally {
                    setLoading(false)
                  }
                }}
              >
                {link ? 'Обновить ссылку' : 'Подключить Telegram'}
              </ControlButton>
            </>
          ) : (
            <p>Администратор ещё не подключил бота для алертов.</p>
          ))}
      </div>
    </Panel>
  )
}
