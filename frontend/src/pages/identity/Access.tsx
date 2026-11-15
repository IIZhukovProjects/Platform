import { useState } from 'react'
import { useNavigate, useLocation } from 'react-router-dom'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import { useResource } from '../../shared/api/model'
import type { Project } from '../../entities/catalog/types'
import type { User, Role, Membership, Invitation, Permission, Scope } from '../../shared/api/types'
import {
  Heading,
  Panel,
  Tabs,
  Table,
  Status,
  date,
  Field,
  Submit,
  useCommand,
  CommandFeedback,
  formData,
  ErrorNotice,
  Busy,
  Empty,
} from '../../shared/ui'

export const accessTabs: [string, string][] = [
  ['/users', 'Пользователи'],
  ['/invitations', 'Приглашения'],
  ['/roles', 'Роли'],
  ['/memberships', 'Назначения'],
  ['/oidc-clients', 'OIDC-клиенты'],
]
function ScopeFields({
  roles,
  roleId,
  setRoleId,
  scope,
  setScope,
  project,
  setProject,
  optional,
}: {
  roles: Role[]
  roleId: string
  setRoleId: (s: string) => void
  scope: Scope['type']
  setScope: (s: Scope['type']) => void
  project: string
  setProject: (s: string) => void
  optional?: boolean
}) {
  const role = roles.find((r) => r.id === roleId)
  const projects = useResource<Project[]>(scope === 'project' ? '/projects' : null)
  return (
    <>
      <Field label="Роль">
        <select
          required={!optional}
          value={roleId}
          onChange={(e) => {
            setRoleId(e.target.value)
            setScope(roles.find((r) => r.id === e.target.value)?.scopeTypes[0] ?? 'platform')
          }}
        >
          <option value="">Выберите роль</option>
          {roles.map((r) => (
            <option key={r.id} value={r.id}>
              {r.name}
            </option>
          ))}
        </select>
      </Field>
      <Field label="Область">
        <select value={scope} onChange={(e) => setScope(e.target.value as Scope['type'])}>
          {(role?.scopeTypes ?? ['platform', 'project']).map((s) => (
            <option key={s} value={s}>
              {s === 'platform' ? 'Платформа' : 'Проект'}
            </option>
          ))}
        </select>
      </Field>
      {scope === 'project' && (
        <>
          <Field label="Проект">
            <select
              name="projectId"
              value={project}
              onChange={(e) => setProject(e.target.value)}
              required
            >
              <option value="">
                {projects.loading ? 'Загрузка проектов…' : 'Выберите проект'}
              </option>
              {project && !projects.data?.some((row) => row.id === project) && (
                <option value={project}>{project}</option>
              )}
              {projects.data?.map((row) => (
                <option key={row.id} value={row.id}>
                  {row.name}
                </option>
              ))}
            </select>
          </Field>
          <ErrorNotice error={projects.error} retry={projects.reload} />
        </>
      )}
    </>
  )
}
export function AccessPage({
  section,
}: {
  section: 'users' | 'invitations' | 'roles' | 'memberships'
}) {
  const navigate = useNavigate(),
    location = useLocation(),
    session = useUnit($session),
    cmd = useCommand(),
    mutate = useCommand()
  const can = (p: string) => allows(session, p, [])
  const users = useResource<User[]>(can('identity.users.read') ? '/users' : null)
  const roles = useResource<Role[]>(can('identity.roles.read') ? '/roles' : null)
  const memberships = useResource<Membership[]>(
    section === 'memberships' && can('identity.users.read') ? '/memberships' : null,
  )
  const canReadInvitations = can('identity.invitations.read') || can('identity.invitations.manage')
  const invitations = useResource<Invitation[]>(
    section === 'invitations' && canReadInvitations ? '/invitations' : null,
  )
  const permissions = useResource<Permission[]>(
    section === 'roles' && can('identity.roles.read') ? '/permissions' : null,
  )
  const [editing, setEditing] = useState<Role | null>(null),
    [editGrant, setEditGrant] = useState<Membership | null>(null),
    [editUser, setEditUser] = useState<User | null>(null),
    [showForm, setShowForm] = useState(false)
  const [roleId, setRoleId] = useState(''),
    [scope, setScope] = useState<Scope['type']>('platform'),
    [project, setProject] = useState(''),
    [userId, setUserId] = useState('')
  const [roleScope, setRoleScope] = useState<Scope['type']>('platform'),
    [selected, setSelected] = useState<string[]>([]),
    [inviteLink, setInviteLink] = useState('')
  const query =
    section === 'users'
      ? users
      : section === 'roles'
        ? roles
        : section === 'memberships'
          ? memberships
          : invitations
  const manage = can(
    section === 'users'
      ? 'identity.users.manage'
      : section === 'roles'
        ? 'identity.roles.manage'
        : section === 'memberships'
          ? 'identity.memberships.manage'
          : 'identity.invitations.manage',
  )
  const visible =
    section === 'users'
      ? can('identity.users.read')
      : section === 'roles'
        ? can('identity.roles.read')
        : section === 'memberships'
          ? can('identity.users.read')
          : canReadInvitations
  const close = () => {
    setShowForm(false)
    setEditing(null)
    setEditGrant(null)
    setEditUser(null)
    cmd.reset()
  }
  const open = () => {
    setEditing(null)
    setEditUser(null)
    setEditGrant(null)
    setShowForm(true)
    setSelected([])
    setRoleId('')
    setUserId('')
    setScope('platform')
    setRoleScope('platform')
    setProject('')
    setInviteLink('')
    cmd.reset()
  }
  return (
    <>
      <Heading
        title={accessTabs.find((t) => t[0] === '/' + section)![1]}
        subtitle="Аккаунты, приглашения и права"
        actions={
          manage && (
            <button
              className={
                'btn primary ' + (section === 'users' ? 'mobile-create' : 'desktop-control')
              }
              onClick={open}
              aria-label={section === 'users' ? 'Добавить пользователя' : undefined}
            >
              {section === 'users' ? (
                <>
                  <span className="desktop-only">Добавить пользователя</span>
                  <span className="mobile-only">Добавить</span>
                </>
              ) : section === 'roles' ? (
                'Создать роль'
              ) : section === 'memberships' ? (
                'Назначить роль'
              ) : (
                'Пригласить'
              )}
            </button>
          )
        }
      />
      <Tabs items={accessTabs.filter(([path]) =>
        path !== '/oidc-clients' || session?.user.platformRole === 'administrator'
      )} />
      {!visible ? (
        <Empty>Недостаточно прав для просмотра этого раздела.</Empty>
      ) : (
        <>
          <ErrorNotice error={query.error} retry={query.reload} />
          {query.loading && !query.data ? (
            <Busy />
          ) : (
            <Panel title={accessTabs.find((t) => t[0] === '/' + section)![1]}>
              {section === 'users' && (
                <Table
                  heads={['Пользователь', 'Логин', 'Статус', 'Последняя активность', '']}
                  rows={(users.data ?? []).map((u) => [
                    <span className="cell-title">
                      <span className="avatar">
                        {(u.name || u.email).slice(0, 2).toUpperCase()}
                      </span>
                      <span className="name">
                        {u.name || u.email}
                        <span className="secondary">{u.email}</span>
                      </span>
                    </span>,
                    u.login ?? '—',
                    <Status value={u.status} />,
                    date(u.lastSeenAt),
                    manage && (
                      <span className="row-actions desktop-control">
                        <button
                          className="btn"
                          onClick={() => {
                            setEditUser(u)
                            setShowForm(true)
                            cmd.reset()
                          }}
                        >
                          Изменить
                        </button>
                        {can('identity.invitations.manage') && (
                          <button
                            className="btn"
                            onClick={() => {
                              navigate('/invitations?userId=' + encodeURIComponent(u.id))
                            }}
                          >
                            Приглашение
                          </button>
                        )}
                      </span>
                    ),
                  ])}
                />
              )}
              {section === 'invitations' && (
                <Table
                  heads={['Получатель', 'Способ', 'Действует до', 'Статус', '']}
                  rows={(invitations.data ?? []).map((i) => [
                    <span>
                      {i.email ?? i.userId ?? 'По ссылке'}
                      <span className="secondary">
                        {i.purpose === 'reset' ? 'Сброс пароля' : 'Регистрация'}
                      </span>
                    </span>,
                    i.delivery === 'link' ? 'Ссылка' : 'Email',
                    date(i.expiresAt),
                    <Status
                      value={
                        i.revoked
                          ? 'revoked'
                          : i.consumedAt
                            ? 'succeeded'
                            : Date.parse(i.expiresAt) < Date.now()
                              ? 'closed'
                              : 'invited'
                      }
                    />,
                    !i.revoked && !i.consumedAt && (
                      <button
                        className="btn"
                        disabled={mutate.busy}
                        onClick={() =>
                          void mutate.run('/invitations/' + i.id, {
                            method: 'DELETE',
                          })
                        }
                      >
                        Отозвать
                      </button>
                    ),
                  ])}
                />
              )}
              {section === 'roles' && (
                <Table
                  heads={['Роль', 'Область', 'Разрешения', '']}
                  rows={(roles.data ?? []).map((r) => [
                    <span className="name">
                      {r.name}
                      <span className="secondary">
                        {r.builtIn ? 'Встроенная · ' : ''}
                        {r.key}
                      </span>
                    </span>,
                    r.scopeTypes.map((s) => (s === 'platform' ? 'Платформа' : 'Проект')).join(', '),
                    <details>
                      <summary>{r.permissions.length} разрешений</summary>
                      <ul>
                        {r.permissions.map((p) => (
                          <li key={p} className="mono">
                            {p}
                          </li>
                        ))}
                      </ul>
                    </details>,
                    manage && !r.builtIn && (
                      <span className="row-actions desktop-control">
                        <button
                          className="btn"
                          onClick={() => {
                            setEditing(r)
                            setShowForm(true)
                            setRoleScope(r.scopeTypes.includes('project') ? 'project' : 'platform')
                            setSelected(r.permissions)
                            cmd.reset()
                          }}
                        >
                          Изменить
                        </button>
                        <button
                          className="btn"
                          disabled={mutate.busy}
                          onClick={() => {
                            if (window.confirm('Удалить роль «' + r.name + '»?'))
                              void mutate.run('/roles/' + r.id, {
                                method: 'DELETE',
                              })
                          }}
                        >
                          Удалить
                        </button>
                      </span>
                    ),
                  ])}
                />
              )}
              {section === 'memberships' && (
                <Table
                  heads={['Пользователь', 'Роль', 'Область', 'Статус', '']}
                  rows={(memberships.data ?? []).map((m) => [
                    users.data?.find((u) => u.id === m.userId)?.email ?? m.userId,
                    roles.data?.find((r) => r.id === m.roleId)?.name ?? m.roleId,
                    m.scope.type === 'platform' ? 'Платформа' : m.scope.projectId,
                    <Status value={m.status} />,
                    manage && (
                      <span className="row-actions desktop-control">
                        <button
                          className="btn"
                          onClick={() => {
                            setEditGrant(m)
                            setUserId(m.userId)
                            setRoleId(m.roleId)
                            setScope(m.scope.type)
                            setProject(m.scope.projectId ?? '')
                            setShowForm(true)
                            cmd.reset()
                          }}
                        >
                          Изменить
                        </button>
                        <button
                          className="btn"
                          disabled={mutate.busy}
                          onClick={() => {
                            if (window.confirm('Отозвать назначение?'))
                              void mutate.run('/memberships/' + m.id, {
                                method: 'DELETE',
                              })
                          }}
                        >
                          Отозвать
                        </button>
                      </span>
                    ),
                  ])}
                />
              )}
              <CommandFeedback command={mutate} />
            </Panel>
          )}
        </>
      )}
      {(showForm ||
        (section === 'invitations' && new URLSearchParams(location.search).has('userId'))) &&
        manage && (
          <Panel
            className={section === 'users' && !editUser ? '' : 'desktop-control'}
            title={
              editUser
                ? 'Изменить пользователя'
                : editing
                  ? 'Изменить роль'
                  : editGrant
                    ? 'Изменить назначение'
                    : section === 'users'
                      ? 'Новый пользователь'
                      : section === 'roles'
                        ? 'Новая роль'
                        : section === 'memberships'
                          ? 'Новое назначение'
                          : 'Новое приглашение'
            }
            action={
              <button
                className="btn"
                onClick={() => {
                  close()
                  navigate(location.pathname, { replace: true })
                }}
              >
                Закрыть
              </button>
            }
          >
            <form
              className="form"
              key={editing?.id ?? editUser?.id ?? editGrant?.id ?? section}
              onSubmit={async (e) => {
                const d = formData(e)
                if (section === 'users') {
                  const body = editUser
                    ? {
                        name: d.name,
                        status: d.status === 'invited' ? undefined : d.status,
                      }
                    : { name: d.name, email: d.email }
                  if (
                    await cmd.run('/users' + (editUser ? '/' + editUser.id : ''), {
                      method: editUser ? 'PATCH' : 'POST',
                      body,
                    })
                  )
                    close()
                }
                if (section === 'roles') {
                  if (
                    await cmd.run('/roles' + (editing ? '/' + editing.id : ''), {
                      method: editing ? 'PUT' : 'POST',
                      body: {
                        key: d.key,
                        name: d.name,
                        description: d.description,
                        permissions: selected,
                        scopeTypes: d.both === 'on' ? ['platform', 'project'] : [roleScope],
                      },
                    })
                  )
                    close()
                }
                if (section === 'memberships') {
                  if (
                    await cmd.run('/memberships' + (editGrant ? '/' + editGrant.id : ''), {
                      method: editGrant ? 'PUT' : 'POST',
                      body: {
                        userId,
                        roleId,
                        scope:
                          scope === 'platform'
                            ? { type: scope }
                            : { type: scope, projectId: project },
                      },
                    })
                  )
                    close()
                }
                if (section === 'invitations') {
                  setInviteLink('')
                  const result = await cmd.run('/invitations', {
                    method: 'POST',
                    body: {
                      email: d.email || undefined,
                      userId: d.userId || undefined,
                      delivery: d.delivery,
                      purpose: d.purpose,
                      memberships: roleId
                        ? [
                            {
                              roleId,
                              scope:
                                scope === 'platform'
                                  ? { type: scope }
                                  : { type: scope, projectId: project },
                            },
                          ]
                        : [],
                    },
                  })
                  if (result) setInviteLink(result.url ?? 'email')
                }
              }}
            >
              {section === 'users' && (
                <>
                  <Field label="Имя">
                    <input
                      autoFocus
                      name="name"
                      defaultValue={editUser?.name}
                      required
                      maxLength={100}
                    />
                  </Field>
                  {!editUser && (
                    <Field label="Email">
                      <input name="email" type="email" required />
                    </Field>
                  )}
                  {editUser && (
                    <Field label="Статус">
                      <select name="status" defaultValue={editUser.status}>
                        {editUser.status === 'invited' && (
                          <option value="invited">Приглашён</option>
                        )}
                        <option value="active">Активен</option>
                        <option value="disabled">Отключён</option>
                      </select>
                    </Field>
                  )}
                  {!editUser && (
                    <p className="subtitle">
                      Аккаунт создаётся в статусе «Приглашён». Для активации выдайте приглашение.
                    </p>
                  )}
                </>
              )}
              {section === 'roles' && (
                <>
                  <Field label="Название">
                    <input name="name" defaultValue={editing?.name} required maxLength={100} />
                  </Field>
                  <Field label="Ключ">
                    <input
                      name="key"
                      defaultValue={editing?.key}
                      required
                      pattern="[a-z][a-z0-9_.\-]{0,99}"
                    />
                  </Field>
                  <Field label="Описание">
                    <textarea name="description" defaultValue={editing?.description} />
                  </Field>
                  <Field label="Область">
                    <select
                      value={roleScope}
                      onChange={(e) => {
                        const s = e.target.value as Scope['type']
                        setRoleScope(s)
                        setSelected(
                          selected.filter((p) =>
                            permissions.data?.find((x) => x.key === p)?.scopeTypes.includes(s),
                          ),
                        )
                      }}
                    >
                      <option value="platform">Платформа</option>
                      <option value="project">Проект</option>
                    </select>
                  </Field>
                  {roleScope === 'project' && (
                    <label className="check-field">
                      <input
                        type="checkbox"
                        name="both"
                        defaultChecked={editing?.scopeTypes.length === 2}
                      />
                      Также разрешить назначение на платформу
                    </label>
                  )}
                  <fieldset className="permission-grid">
                    <legend>Разрешения</legend>
                    {permissions.error && <ErrorNotice error={permissions.error} />}{' '}
                    {(permissions.data ?? [])
                      .filter((p) => p.scopeTypes.includes(roleScope))
                      .map((p) => (
                        <label className="check-field" key={p.key}>
                          <input
                            type="checkbox"
                            checked={selected.includes(p.key)}
                            onChange={(e) =>
                              setSelected(
                                e.target.checked
                                  ? [...selected, p.key]
                                  : selected.filter((x) => x !== p.key),
                              )
                            }
                          />
                          <span className="mono">{p.key}</span>
                        </label>
                      ))}
                  </fieldset>
                </>
              )}
              {(section === 'memberships' || section === 'invitations') && (
                <>
                  {section === 'memberships' ? (
                    <Field label="Пользователь">
                      <select
                        required
                        disabled={!!editGrant}
                        value={userId}
                        onChange={(e) => setUserId(e.target.value)}
                      >
                        <option value="">Выберите пользователя</option>
                        {(users.data ?? []).map((u) => (
                          <option key={u.id} value={u.id}>
                            {u.email}
                          </option>
                        ))}
                      </select>
                    </Field>
                  ) : (
                    <>
                      <Field
                        label="Пользователь"
                        hint="Для сброса пароля выберите существующего пользователя."
                      >
                        <select
                          name="userId"
                          defaultValue={new URLSearchParams(location.search).get('userId') ?? ''}
                        >
                          <option value="">Новый получатель</option>
                          {(users.data ?? []).map((u) => (
                            <option key={u.id} value={u.id}>
                              {u.email} · {u.status}
                            </option>
                          ))}
                        </select>
                      </Field>
                      <Field label="Email (необязательно для ссылки)">
                        <input name="email" type="email" />
                      </Field>
                      <Field label="Доставка">
                        <select name="delivery">
                          <option value="link">Ссылка</option>
                          <option value="email">Email</option>
                        </select>
                      </Field>
                      <Field label="Назначение">
                        <select name="purpose">
                          <option value="enroll">Регистрация</option>
                          <option value="reset">Сброс пароля</option>
                        </select>
                      </Field>
                    </>
                  )}
                  {(section === 'memberships' || can('identity.memberships.manage')) && (
                    <ScopeFields
                      roles={roles.data ?? []}
                      roleId={roleId}
                      setRoleId={setRoleId}
                      scope={scope}
                      setScope={setScope}
                      project={project}
                      setProject={setProject}
                      optional={section === 'invitations'}
                    />
                  )}
                </>
              )}
              <CommandFeedback command={cmd} />
              {inviteLink && (
                <div className="notice success" role="status">
                  {inviteLink === 'email' ? (
                    'Письмо передано серверу доставки.'
                  ) : (
                    <div>
                      <strong>Ссылка доступна только сейчас</strong>
                      <input
                        aria-label="Ссылка приглашения"
                        readOnly
                        value={inviteLink}
                        onFocus={(e) => e.currentTarget.select()}
                      />
                      <button
                        type="button"
                        className="text-link"
                        onClick={() => void navigator.clipboard.writeText(inviteLink)}
                      >
                        Копировать ссылку
                      </button>
                    </div>
                  )}
                </div>
              )}
              <Submit busy={cmd.busy}>
                {section === 'invitations'
                  ? 'Выдать приглашение'
                  : editUser || editing || editGrant
                    ? 'Сохранить'
                    : 'Создать'}
              </Submit>
            </form>
          </Panel>
        )}
    </>
  )
}
