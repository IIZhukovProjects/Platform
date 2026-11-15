import { useState } from 'react'
import { useUnit } from 'effector-react'
import { $session } from '../../entities/session/model'
import { useResource } from '../../shared/api/model'
import {
  Busy,
  CommandFeedback,
  Empty,
  ErrorNotice,
  Field,
  Heading,
  Panel,
  Submit,
  Table,
  Tabs,
  formData,
  useCommand,
} from '../../shared/ui'
import { accessTabs } from './Access'

interface OAuthClient {
  id: string
  redirect_uri: string
  admins_only: boolean
  enabled: boolean
}

export function OIDCClientsPage() {
  const session = useUnit($session)
  const admin = session?.user.platformRole === 'administrator'
  const clients = useResource<OAuthClient[]>(admin ? '/oidc/clients' : null)
  const create = useCommand()
  const disable = useCommand()
  const [credential, setCredential] = useState<{ clientId: string; secret: string }>()
  return (
    <>
      <Heading title="OIDC-клиенты" subtitle="Вход в приложения через аккаунт Platform" />
      <Tabs items={accessTabs.filter(([path]) => path !== '/oidc-clients' || admin)} />
      {admin ? (
        <>
          <Panel title="Клиенты">
            <ErrorNotice error={clients.error} retry={clients.reload} />
            <CommandFeedback command={disable} />
            {clients.loading && !clients.data ? (
              <Busy />
            ) : (
              <Table
                heads={['Client ID', 'Callback URL', 'Доступ', 'Статус', '']}
                rows={(clients.data ?? []).map((client) => [
                  <code>{client.id}</code>,
                  client.redirect_uri,
                  client.admins_only ? 'Администраторы' : 'Активные пользователи',
                  client.enabled ? 'Активен' : 'Отключён',
                  client.enabled && (
                    <button
                      className="btn"
                      type="button"
                      disabled={disable.busy}
                      onClick={async () => {
                        if (await disable.run('/oidc/clients/' + client.id, { method: 'DELETE' }))
                          clients.reload()
                      }}
                    >
                      Отключить
                    </button>
                  ),
                ])}
              />
            )}
          </Panel>
          <Panel title="Зарегистрировать приложение">
            <form
              className="form padded"
              onSubmit={async (event) => {
                const values = formData(event)
                const result = await create.run('/oidc/clients', {
                  method: 'POST',
                  body: {
                    client_id: values.client_id,
                    redirect_uri: values.redirect_uri,
                    admins_only: values.access === 'admin',
                  },
                })
                if (result) {
                  setCredential({ clientId: result.id, secret: result.client_secret })
                  create.reset()
                  clients.reload()
                }
              }}
            >
              <Field label="Client ID">
                <input
                  name="client_id"
                  required
                  maxLength={64}
                  pattern="[a-z0-9][a-z0-9_\-]{0,63}"
                  placeholder="llm-gateway-prod"
                />
              </Field>
              <Field label="HTTPS callback URL">
                <input
                  name="redirect_uri"
                  type="url"
                  required
                  maxLength={2048}
                  placeholder="https://example.ru/api/auth/callback"
                />
              </Field>
              <Field label="Доступ">
                <select name="access">
                  <option value="active">Все активные пользователи</option>
                  <option value="admin">Только администраторы</option>
                </select>
              </Field>
              <Submit busy={create.busy}>Зарегистрировать</Submit>
              <CommandFeedback command={create} />
            </form>
            {credential && (
              <div className="padded" role="status">
                <p>
                  Секрет клиента {credential.clientId} показан один раз. Сохраните его на backend
                  приложения.
                </p>
                <input aria-label="Секрет OIDC-клиента" value={credential.secret} readOnly />
                <button
                  type="button"
                  className="btn"
                  onClick={() => void navigator.clipboard.writeText(credential.secret)}
                >
                  Скопировать
                </button>
                <button type="button" className="btn" onClick={() => setCredential(undefined)}>
                  Закрыть
                </button>
              </div>
            )}
            <div className="padded">
              <a href="/api/v1/oidc/.well-known/openid-configuration">OIDC Discovery</a>
            </div>
          </Panel>
        </>
      ) : (
        <Empty>Для регистрации приложений нужен доступ администратора.</Empty>
      )}
    </>
  )
}
