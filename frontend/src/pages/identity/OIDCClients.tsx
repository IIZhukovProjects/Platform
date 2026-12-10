import { ModalSurface, type ModalHandle } from '../../shared/ui/ModalSurface'
import { ControlButton, ControlInput, ControlSelect } from '../../shared/ui/controls'
import { useEffect, useRef, useState } from 'react'
import { Check, Copy, X, Plus } from 'lucide-react'
import { Link } from 'react-router-dom'
import { secretPath } from '../../entities/secret/types'
import { useUnit } from 'effector-react'
import { $session } from '../../entities/session/model'
import { request } from '../../shared/api/client'
import { invalidate, useResource } from '../../shared/api/model'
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
  formData,
  useCommand,
} from '../../shared/ui'
import { EditorDialog } from '../../shared/ui/EditorDialog'
import { AccessNavigation } from './Access'
import './oidc-clients.css'

interface OAuthClient {
  id: string
  redirect_uri: string
  admins_only: boolean
  enabled: boolean
}

interface ClientCredential {
  clientId: string
  secret: string
  secretId: string
}

function ClientCredentialDialog({
  credential,
  onClose,
}: {
  credential: ClientCredential
  onClose: () => void
}) {
  const dialog = useRef<ModalHandle>(null)
  const input = useRef<HTMLInputElement>(null)
  const [copy, setCopy] = useState<'idle' | 'done' | 'failed'>('idle')

  useEffect(() => {
    if (dialog.current && !dialog.current.open) dialog.current.showModal()
  }, [])

  async function copySecret() {
    try {
      await navigator.clipboard.writeText(credential.secret)
      setCopy('done')
    } catch {
      input.current?.select()
      setCopy('failed')
    }
  }

  return (
    <ModalSurface
      size="s"
      ref={dialog}
      className="oidc-credential-dialog"
      aria-labelledby="oidc-credential-title"
      onClose={onClose}
    >
      <h2 id="oidc-credential-title">Приложение зарегистрировано</h2>
      <p>
        Секрет клиента <code>{credential.clientId}</code> сохранён в{' '}
        <Link to={secretPath(credential.secretId)}>секретнице</Link>.
      </p>
      <Field label="Секрет OIDC-клиента">
        <ControlInput ref={input} value={credential.secret} readOnly spellCheck={false} />
      </Field>
      {copy === 'failed' && (
        <p role="alert">Не удалось скопировать автоматически. Скопируйте выделенный секрет.</p>
      )}
      <div className="oidc-credential-actions">
        <ControlButton className="btn primary" type="button" onClick={copySecret}>
          {copy === 'done' ? <Check aria-hidden="true" /> : <Copy aria-hidden="true" />}
          <span aria-live="polite">{copy === 'done' ? 'Скопировано' : 'Скопировать'}</span>
        </ControlButton>
        <ControlButton className="btn" type="button" onClick={() => dialog.current?.close()}>
          <X aria-hidden="true" />
          Закрыть
        </ControlButton>
      </div>
    </ModalSurface>
  )
}

export function OIDCClientsPage() {
  const session = useUnit($session)
  const admin = session?.user.platformRole === 'administrator'
  const clients = useResource<OAuthClient[]>(admin ? '/oidc/clients' : null)
  const [clientStatus, setClientStatus] = useState('active')
  const [showForm, setShowForm] = useState(false)
  const [creating, setCreating] = useState(false)
  const [createError, setCreateError] = useState<unknown>()
  const disable = useCommand()
  const [credential, setCredential] = useState<ClientCredential>()
  return (
    <>
      <Heading title="OIDC-клиенты" />
      <AccessNavigation />
      {admin ? (
        <>
          <Panel className="access-list access-list-oidc">
            <div className="access-list-toolbar">
              <h2>Клиенты</h2>
              <ControlButton
                className="btn primary"
                iconOnly
                onClick={() => {
                  setCreateError(undefined)
                  setShowForm(true)
                }}
              >
                <Plus />
                Зарегистрировать приложение
              </ControlButton>
            </div>
            <div className="section-filters access-filters">
              <Field label="Статус клиента">
                <ControlSelect
                  value={clientStatus}
                  onChange={(event) => setClientStatus(event.target.value)}
                >
                  <option value="active">Активные</option>
                  <option value="">Все статусы</option>
                  <option value="disabled">Отключённые</option>
                </ControlSelect>
              </Field>
            </div>
            <ErrorNotice error={clients.error} retry={clients.reload} />
            <CommandFeedback command={disable} />
            {clients.loading && !clients.data ? (
              <Busy />
            ) : (
              <Table
                heads={['Client ID', 'Callback URL', 'Доступ', 'Статус', '']}
                rows={(clients.data ?? [])
                  .filter(
                    (client) => !clientStatus || client.enabled === (clientStatus === 'active'),
                  )
                  .map((client) => [
                    <code>{client.id}</code>,
                    client.redirect_uri,
                    client.admins_only ? 'Администраторы' : 'Активные пользователи',
                    client.enabled ? 'Активен' : 'Отключён',
                    client.enabled && (
                      <ControlButton
                        className="btn"
                        type="button"
                        disabled={disable.busy}
                        onClick={async () => {
                          if (await disable.run('/oidc/clients/' + client.id, { method: 'DELETE' }))
                            clients.reload()
                        }}
                      >
                        Отключить
                      </ControlButton>
                    ),
                  ])}
              />
            )}
          </Panel>
          {showForm && (
            <EditorDialog
              title="Зарегистрировать приложение"
              busy={creating}
              close={() => setShowForm(false)}
            >
              <form
                className="form padded"
                onSubmit={async (event) => {
                  const values = formData(event)
                  if (creating) return
                  setCreating(true)
                  setCreateError(undefined)
                  try {
                    const result = await request<{
                      id: string
                      client_secret: string
                      secret_id: string
                    }>('/oidc/clients', {
                      method: 'POST',
                      body: {
                        client_id: values.client_id,
                        redirect_uri: values.redirect_uri,
                        admins_only: values.access === 'admin',
                      },
                    })
                    setShowForm(false)
                    setCredential({
                      clientId: result.id,
                      secret: result.client_secret,
                      secretId: result.secret_id,
                    })
                    invalidate()
                  } catch (error) {
                    setCreateError(error)
                  } finally {
                    setCreating(false)
                  }
                }}
              >
                <Field label="Client ID">
                  <ControlInput
                    name="client_id"
                    required
                    maxLength={64}
                    pattern="[a-z0-9][a-z0-9_\-]{0,63}"
                    placeholder="llm-gateway-prod"
                  />
                </Field>
                <Field label="HTTPS callback URL">
                  <ControlInput
                    name="redirect_uri"
                    type="url"
                    required
                    maxLength={2048}
                    placeholder="https://example.ru/api/auth/callback"
                  />
                </Field>
                <Field label="Доступ">
                  <ControlSelect name="access">
                    <option value="active">Все активные пользователи</option>
                    <option value="admin">Только администраторы</option>
                  </ControlSelect>
                </Field>
                {createError instanceof Error && (
                  <p role="alert" className="text-red">
                    {createError.message}
                  </p>
                )}
                <div className="row-actions">
                  <ControlButton
                    type="button"
                    className="btn"
                    disabled={creating}
                    onClick={() => setShowForm(false)}
                  >
                    Отмена
                  </ControlButton>
                  <Submit busy={creating}>Зарегистрировать</Submit>
                </div>
              </form>
            </EditorDialog>
          )}
          {credential && (
            <ClientCredentialDialog
              credential={credential}
              onClose={() => setCredential(undefined)}
            />
          )}
          <div className="padded">
            <a href="/api/v1/oidc/.well-known/openid-configuration">OIDC Discovery</a>
          </div>
        </>
      ) : (
        <Empty>Для регистрации приложений нужен доступ администратора.</Empty>
      )}
    </>
  )
}
