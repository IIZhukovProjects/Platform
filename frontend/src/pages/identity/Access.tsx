import { confirmAction } from '../../shared/ui/Confirmations'
import { Avatar } from '@gravity-ui/uikit'
import {
  ControlButton,
  ControlInput,
  ControlSelect,
  ControlTextarea,
} from '../../shared/ui/controls'
import { useState } from 'react'
import { Link, useNavigate, useLocation, useParams } from 'react-router-dom'
import { ChevronRight, Plus, Pencil, KeyRound, Mail, Shield, Users } from 'lucide-react'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import { useResource } from '../../shared/api/model'
import type { Project } from '../../entities/catalog/types'
import type { User, Role, Membership, Invitation, Permission, Scope } from '../../shared/api/types'
import {
  Heading,
  Panel,
  Table,
  Status,
  KV,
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

import { EditorDialog } from '../../shared/ui/EditorDialog'
import { PageBreadcrumb } from '../../shared/ui/PageBreadcrumb'
import './access.css'

const accessPages = [
  { path: '/users', label: 'Пользователи', icon: Users, permission: 'identity.users.read' },
  {
    path: '/invitations',
    label: 'Приглашения',
    icon: Mail,
    permission: 'identity.invitations.read',
  },
  { path: '/roles', label: 'Роли', icon: Shield, permission: 'identity.roles.read' },
  { path: '/memberships', label: 'Назначения', icon: KeyRound, permission: 'identity.users.read' },
  { path: '/oidc-clients', label: 'OIDC-клиенты', icon: KeyRound, permission: null },
]

export function AccessNavigation() {
  const session = useUnit($session)
  const location = useLocation()
  return (
    <nav className="access-navigation" aria-label="Разделы доступа">
      {accessPages
        .filter(({ path, permission }) =>
          permission
            ? allows(session, permission, []) ||
              (path === '/invitations' && allows(session, 'identity.invitations.manage', []))
            : session?.user.platformRole === 'administrator',
        )
        .map(({ path, label, icon: Icon }) => (
          <Link key={path} to={path} aria-current={location.pathname === path ? 'page' : undefined}>
            <Icon size={16} aria-hidden="true" /> {label}
          </Link>
        ))}
    </nav>
  )
}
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
        <ControlSelect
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
        </ControlSelect>
      </Field>
      <Field label="Область">
        <ControlSelect value={scope} onChange={(e) => setScope(e.target.value as Scope['type'])}>
          {(role?.scopeTypes ?? ['platform', 'project']).map((s) => (
            <option key={s} value={s}>
              {s === 'platform' ? 'Платформа' : 'Проект'}
            </option>
          ))}
        </ControlSelect>
      </Field>
      {scope === 'project' && (
        <>
          <Field label="Проект">
            <ControlSelect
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
            </ControlSelect>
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
  const { id } = useParams()
  const selectedId = section === 'users' ? id : undefined
  const filterUser = new URLSearchParams(location.search).get('userId') ?? ''
  const users = useResource<User[]>(!selectedId && can('identity.users.read') ? '/users' : null)
  const account = useResource<User>(
    selectedId && can('identity.users.read') ? '/users/' + encodeURIComponent(selectedId) : null,
  )
  const roles = useResource<Role[]>(can('identity.roles.read') ? '/roles' : null)
  const memberships = useResource<Membership[]>(
    (section === 'memberships' || selectedId) && can('identity.users.read')
      ? '/memberships' + (selectedId ? '?userId=' + encodeURIComponent(selectedId) : '')
      : null,
  )
  const projects = useResource<Project[]>(
    (section === 'memberships' || selectedId) && allows(session, 'project.read')
      ? '/projects'
      : null,
  )
  const projectName = (projectId: string | null | undefined) =>
    projects.data?.find((project) => project.id === projectId)?.name ?? projectId
  const filterAccount = users.data?.find((user) => user.id === filterUser)
  const [membershipStatus, setMembershipStatus] = useState('active')
  const [invitationStatus, setInvitationStatus] = useState('active')
  const [purpose, setPurpose] = useState(
    new URLSearchParams(location.search).get('purpose') === 'reset' ? 'reset' : 'enroll',
  )
  const [search, setSearch] = useState('')
  const [userStatus, setUserStatus] = useState('active')
  const needle = search.trim().toLocaleLowerCase('ru')
  const filteredUsers = (users.data ?? []).filter(
    (user) =>
      (!userStatus || user.status === userStatus) &&
      [user.name, user.email, user.login ?? ''].some((value) =>
        value.toLocaleLowerCase('ru').includes(needle),
      ),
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
      ? selectedId
        ? account
        : users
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
    setPurpose(new URLSearchParams(location.search).get('purpose') === 'reset' ? 'reset' : 'enroll')
    setEditing(null)
    setEditUser(null)
    setEditGrant(null)
    setShowForm(true)
    setSelected([])
    setRoleId('')
    setUserId(filterUser)
    setScope('platform')
    setRoleScope('platform')
    setProject('')
    setInviteLink('')
    cmd.reset()
  }
  const contextActions =
    manage &&
    (selectedId ? (
      account.data && (
        <ControlButton
          className="btn"
          onClick={() => {
            setEditUser(account.data!)
            setShowForm(true)
            cmd.reset()
          }}
          iconOnly
        >
          <Pencil />
          Редактировать
        </ControlButton>
      )
    ) : (
      <ControlButton
        className={'btn primary ' + (section === 'users' ? 'mobile-create' : 'desktop-control')}
        iconOnly
        onClick={open}
        aria-label={
          section === 'users'
            ? 'Добавить пользователя'
            : section === 'roles'
              ? 'Создать роль'
              : section === 'memberships'
                ? 'Назначить роль'
                : 'Пригласить'
        }
      >
        <Plus />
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
      </ControlButton>
    ))
  return (
    <>
      {selectedId && (
        <PageBreadcrumb
          items={[
            { label: 'Пользователи', to: '/users' },
            {
              label: selectedId
                ? account.data?.name || account.data?.email || 'Пользователь'
                : accessPages.find((item) => item.path === '/' + section)!.label,
              to: selectedId ? '/users/' + selectedId : '/' + section,
            },
          ]}
        />
      )}
      <Heading
        title={
          selectedId
            ? account.data?.name || account.data?.email || 'Пользователь'
            : accessPages.find((item) => item.path === '/' + section)!.label
        }
        subtitle={selectedId ? account.data?.email : filterAccount?.name || filterAccount?.email}
        actions={selectedId ? contextActions : undefined}
      />
      {!selectedId && <AccessNavigation />}
      {(showForm ||
        (section === 'invitations' && new URLSearchParams(location.search).has('userId'))) &&
        manage && (
          <EditorDialog
            busy={cmd.busy}
            close={() => {
              close()
              if (section === 'invitations') navigate(location.pathname, { replace: true })
            }}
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
                  const saved = (await cmd.run(
                    '/users' + (editUser ? '/' + encodeURIComponent(editUser.id) : ''),
                    {
                      method: editUser ? 'PATCH' : 'POST',
                      body,
                    },
                  )) as User | undefined
                  if (saved) {
                    close()
                    if (!editUser && saved.id) navigate('/users/' + encodeURIComponent(saved.id))
                  }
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
                      ...(d.purpose === 'reset'
                        ? {}
                        : {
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
                          }),
                    },
                  })
                  if (result) setInviteLink(result.url ?? 'email')
                }
              }}
            >
              {section === 'users' && (
                <>
                  <Field label="Имя">
                    <ControlInput
                      autoFocus
                      name="name"
                      defaultValue={editUser?.name}
                      required
                      maxLength={100}
                    />
                  </Field>
                  {!editUser && (
                    <Field label="Email">
                      <ControlInput name="email" type="email" required />
                    </Field>
                  )}
                  {editUser && (
                    <Field label="Статус">
                      <ControlSelect name="status" defaultValue={editUser.status}>
                        {editUser.status === 'invited' && (
                          <option value="invited">Приглашён</option>
                        )}
                        <option value="active">Активен</option>
                        <option value="disabled">Отключён</option>
                      </ControlSelect>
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
                    <ControlInput
                      name="name"
                      defaultValue={editing?.name}
                      required
                      maxLength={100}
                    />
                  </Field>
                  <Field label="Ключ">
                    <ControlInput
                      name="key"
                      defaultValue={editing?.key}
                      required
                      pattern="[a-z][a-z0-9_.\-]{0,99}"
                    />
                  </Field>
                  <Field label="Описание">
                    <ControlTextarea name="description" defaultValue={editing?.description} />
                  </Field>
                  <Field label="Область">
                    <ControlSelect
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
                    </ControlSelect>
                  </Field>
                  {roleScope === 'project' && (
                    <ControlInput
                      type="checkbox"
                      name="both"
                      defaultChecked={editing?.scopeTypes.length === 2}
                      className="check-field"
                    >
                      Также разрешить назначение на платформу
                    </ControlInput>
                  )}
                  <fieldset className="permission-grid">
                    <legend>Разрешения</legend>
                    {permissions.error && <ErrorNotice error={permissions.error} />}{' '}
                    {(permissions.data ?? [])
                      .filter((p) => p.scopeTypes.includes(roleScope))
                      .map((p) => (
                        <ControlInput
                          type="checkbox"
                          checked={selected.includes(p.key)}
                          onChange={(e) =>
                            setSelected(
                              e.target.checked
                                ? [...selected, p.key]
                                : selected.filter((x) => x !== p.key),
                            )
                          }
                          className="check-field"
                          key={p.key}
                        >
                          <span className="mono">{p.key}</span>
                        </ControlInput>
                      ))}
                  </fieldset>
                </>
              )}
              {(section === 'memberships' || section === 'invitations') && (
                <>
                  {section === 'memberships' ? (
                    <Field label="Пользователь">
                      <ControlSelect
                        required
                        disabled={!!editGrant}
                        value={userId}
                        onChange={(e) => setUserId(e.target.value)}
                      >
                        <option value="">Выберите пользователя</option>
                        {userId && !users.data?.some((user) => user.id === userId) && (
                          <option value={userId}>{userId}</option>
                        )}
                        {(users.data ?? []).map((u) => (
                          <option key={u.id} value={u.id}>
                            {u.email}
                          </option>
                        ))}
                      </ControlSelect>
                    </Field>
                  ) : (
                    <>
                      <Field
                        label="Пользователь"
                        hint="Для сброса пароля выберите существующего пользователя."
                      >
                        <ControlSelect
                          name="userId"
                          defaultValue={new URLSearchParams(location.search).get('userId') ?? ''}
                        >
                          <option value="">Новый получатель</option>
                          {filterUser && !filterAccount && (
                            <option value={filterUser}>{filterUser}</option>
                          )}
                          {(users.data ?? []).map((u) => (
                            <option key={u.id} value={u.id}>
                              {u.email} · {u.status}
                            </option>
                          ))}
                        </ControlSelect>
                      </Field>
                      <Field label="Email (необязательно для ссылки)">
                        <ControlInput name="email" type="email" />
                      </Field>
                      <Field label="Доставка">
                        <ControlSelect name="delivery">
                          <option value="link">Ссылка</option>
                          <option value="email">Email</option>
                        </ControlSelect>
                      </Field>
                      <Field label="Назначение">
                        <ControlSelect
                          name="purpose"
                          value={purpose}
                          onChange={(event) => {
                            setPurpose(event.target.value)
                            if (event.target.value === 'reset') setRoleId('')
                          }}
                        >
                          <option value="enroll">Регистрация</option>
                          <option value="reset">Сброс пароля</option>
                        </ControlSelect>
                      </Field>
                    </>
                  )}
                  {(section === 'memberships' ||
                    (purpose !== 'reset' && can('identity.memberships.manage'))) && (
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
                      <ControlInput
                        aria-label="Ссылка приглашения"
                        readOnly
                        value={inviteLink}
                        onFocus={(e) => e.currentTarget.select()}
                      />
                      <ControlButton
                        type="button"
                        className="text-link"
                        onClick={() => void navigator.clipboard.writeText(inviteLink)}
                      >
                        Копировать ссылку
                      </ControlButton>
                    </div>
                  )}
                </div>
              )}
              {cmd.error && (
                <p className="text-red" role="alert">
                  {cmd.error.message}
                </p>
              )}
              <div className="row-actions">
                <ControlButton
                  type="button"
                  className="btn"
                  disabled={cmd.busy}
                  onClick={() => {
                    close()
                    if (section === 'invitations') navigate(location.pathname, { replace: true })
                  }}
                >
                  Закрыть
                </ControlButton>
                <Submit busy={cmd.busy}>
                  {section === 'invitations'
                    ? 'Выдать приглашение'
                    : editUser || editing || editGrant
                      ? 'Сохранить'
                      : 'Создать'}
                </Submit>
              </div>
            </form>
          </EditorDialog>
        )}
      {!visible ? (
        <Empty>Недостаточно прав для просмотра этого раздела.</Empty>
      ) : (
        <>
          <ErrorNotice error={query.error} retry={query.reload} />
          {query.loading && !query.data ? (
            <Busy />
          ) : (
            <Panel className={'access-list access-list-' + section} action={undefined}>
              {!selectedId && !['users', 'invitations', 'memberships'].includes(section) && (
                <div className="access-list-toolbar">
                  <h2>{accessPages.find((item) => item.path === '/' + section)!.label}</h2>
                  {contextActions}
                </div>
              )}
              {section === 'users' && selectedId && account.data && (
                <>
                  <KV label="Статус">
                    <Status value={account.data.status} />
                  </KV>
                  <KV label="Логин">{account.data.login}</KV>
                  <KV label="Роль на платформе">
                    {account.data.platformRole === 'administrator' ? 'Администратор' : 'Участник'}
                  </KV>
                  <KV label="Последняя активность">{date(account.data.lastSeenAt)}</KV>
                  {can('identity.invitations.manage') && (
                    <Link
                      className="access-user-link"
                      to={
                        '/invitations?userId=' +
                        encodeURIComponent(selectedId) +
                        (account.data.status === 'active' ? '&purpose=reset' : '')
                      }
                    >
                      <Mail size={16} aria-hidden="true" /> Приглашение или сброс пароля{' '}
                      <ChevronRight size={14} aria-hidden="true" />
                    </Link>
                  )}
                </>
              )}
              {section === 'users' && !selectedId && (
                <>
                  <div className="section-filters access-filters">
                    <div className="access-filter-action">{contextActions}</div>
                    <Field label="Поиск">
                      <ControlInput
                        type="search"
                        aria-label="Поиск пользователей"
                        placeholder="Имя, логин или email"
                        value={search}
                        onChange={(event) => setSearch(event.target.value)}
                      />
                    </Field>
                    <Field label="Статус">
                      <ControlSelect
                        aria-label="Статус пользователя"
                        value={userStatus}
                        onChange={(event) => setUserStatus(event.target.value)}
                      >
                        <option value="">Все статусы</option>
                        <option value="active">Активен</option>
                        <option value="invited">Приглашён</option>
                        <option value="disabled">Отключён</option>
                      </ControlSelect>
                    </Field>
                  </div>
                  {users.data &&
                    (filteredUsers.length ? (
                      <Table
                        heads={['Пользователь', 'Логин', 'Статус', 'Последняя активность']}
                        rows={filteredUsers.map((user) => [
                          <Link className="cell-title" to={'/users/' + encodeURIComponent(user.id)}>
                            <Avatar
                              text={(user.name || user.email).slice(0, 2).toUpperCase()}
                              size="s"
                              theme="brand"
                            />
                            <span className="name">
                              {user.name || user.email}
                              {user.name && <span className="secondary">{user.email}</span>}
                            </span>
                          </Link>,
                          user.login ?? '—',
                          <Status value={user.status} />,
                          date(user.lastSeenAt),
                        ])}
                      />
                    ) : (
                      <Empty>Пользователи не найдены.</Empty>
                    ))}
                </>
              )}
              {section === 'invitations' && (
                <>
                  <div className="section-filters access-filters">
                    <div className="access-filter-action">{contextActions}</div>
                    <Field label="Статус">
                      <ControlSelect
                        aria-label="Статус приглашения"
                        value={invitationStatus}
                        onChange={(event) => setInvitationStatus(event.target.value)}
                      >
                        <option value="active">Активные</option>
                        <option value="">Все статусы</option>
                        <option value="revoked">Отозванные</option>
                        <option value="expired">Истёкшие</option>
                        <option value="accepted">Принятые</option>
                      </ControlSelect>
                    </Field>
                  </div>
                  <Table
                    heads={['Получатель', 'Способ', 'Действует до', 'Статус']}
                    rows={(invitations.data ?? [])
                      .filter(
                        (i) =>
                          (!filterUser || i.userId === filterUser) &&
                          (!invitationStatus ||
                            (i.revoked
                              ? 'revoked'
                              : i.consumedAt
                                ? 'accepted'
                                : Date.parse(i.expiresAt) < Date.now()
                                  ? 'expired'
                                  : 'active') === invitationStatus),
                      )
                      .map((i) => [
                        <span>
                          {i.email ?? i.userId ?? 'По ссылке'}
                          <span className="secondary">
                            {i.purpose === 'reset' ? 'Сброс пароля' : 'Регистрация'}
                          </span>
                        </span>,
                        i.delivery === 'link' ? 'Ссылка' : 'Email',
                        date(i.expiresAt),
                        <span className="invitation-status-actions">
                          {!i.revoked && !i.consumedAt && (
                            <ControlButton
                              className="btn"
                              disabled={mutate.busy}
                              onClick={() =>
                                void mutate.run('/invitations/' + i.id, {
                                  method: 'DELETE',
                                })
                              }
                            >
                              Отозвать
                            </ControlButton>
                          )}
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
                          />
                        </span>,
                      ])}
                  />
                </>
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
                        <ControlButton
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
                        </ControlButton>
                        <ControlButton
                          className="btn"
                          disabled={mutate.busy}
                          onClick={async () => {
                            if (await confirmAction('Удалить роль «' + r.name + '»?'))
                              void mutate.run('/roles/' + r.id, {
                                method: 'DELETE',
                              })
                          }}
                        >
                          Удалить
                        </ControlButton>
                      </span>
                    ),
                  ])}
                />
              )}
              {section === 'memberships' && (
                <>
                  <div className="section-filters access-filters">
                    <div className="access-filter-action">{contextActions}</div>
                    <Field label="Статус назначения">
                      <ControlSelect
                        value={membershipStatus}
                        onChange={(event) => setMembershipStatus(event.target.value)}
                      >
                        <option value="active">Активные</option>
                        <option value="">Все статусы</option>
                        <option value="revoked">Отозванные</option>
                      </ControlSelect>
                    </Field>
                  </div>
                  <Table
                    heads={['Пользователь', 'Роль', 'Область', 'Статус', '']}
                    rows={(memberships.data ?? [])
                      .filter(
                        (m) =>
                          (!filterUser || m.userId === filterUser) &&
                          (!membershipStatus || m.status === membershipStatus),
                      )
                      .map((m) => [
                        users.data?.find((u) => u.id === m.userId)?.email ?? m.userId,
                        roles.data?.find((r) => r.id === m.roleId)?.name ?? m.roleId,
                        m.scope.type === 'platform' ? 'Платформа' : projectName(m.scope.projectId),
                        <Status value={m.status} />,
                        manage && (
                          <span className="row-actions desktop-control">
                            <ControlButton
                              className="btn danger"
                              disabled={mutate.busy}
                              onClick={async () => {
                                if (await confirmAction('Отозвать назначение?'))
                                  void mutate.run('/memberships/' + m.id, {
                                    method: 'DELETE',
                                  })
                              }}
                            >
                              Отозвать
                            </ControlButton>
                            <ControlButton
                              iconOnly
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
                              <Pencil />
                              Изменить
                            </ControlButton>
                          </span>
                        ),
                      ])}
                  />
                </>
              )}
              <CommandFeedback command={mutate} />
            </Panel>
          )}
        </>
      )}
      {visible && selectedId && account.data && (
        <UserRoles
          userId={selectedId}
          roles={roles.data ?? []}
          canManage={can('identity.memberships.manage')}
          rows={memberships.data?.filter((grant) => grant.userId === selectedId)}
          loading={memberships.loading}
          error={memberships.error}
          reload={memberships.reload}
          projectName={projectName}
        />
      )}
    </>
  )
}

function UserRoles({
  userId,
  roles,
  rows,
  canManage,
  loading,
  error,
  reload,
  projectName,
}: {
  userId: string
  roles: Role[]
  rows?: Membership[]
  canManage: boolean
  loading: boolean
  error: unknown
  reload: () => void
  projectName: (id: string | null | undefined) => string | null | undefined
}) {
  const [editing, setEditing] = useState<Membership | 'new' | null>(null)
  const [roleId, setRoleId] = useState('')
  const [scope, setScope] = useState<Scope['type']>('platform')
  const [project, setProject] = useState('')
  const command = useCommand()
  const revoke = useCommand()
  const open = (grant: Membership | 'new') => {
    command.reset()
    setRoleId(grant === 'new' ? '' : grant.roleId)
    setScope(grant === 'new' ? 'platform' : grant.scope.type)
    setProject(grant === 'new' ? '' : (grant.scope.projectId ?? ''))
    setEditing(grant)
  }
  return (
    <Panel
      title="Назначенные роли"
      action={
        canManage && (
          <ControlButton className="btn" onClick={() => open('new')}>
            Назначить роль
          </ControlButton>
        )
      }
    >
      <ErrorNotice error={error} retry={reload} />
      <CommandFeedback command={revoke} />
      {loading && !rows && <Busy />}
      {rows &&
        (rows.length ? (
          <Table
            heads={['Роль', 'Область', 'Статус', ...(canManage ? ['Действия'] : [])]}
            rows={rows.map((grant) => [
              roles.find((role) => role.id === grant.roleId)?.name ?? grant.roleId,
              grant.scope.type === 'platform' ? 'Платформа' : projectName(grant.scope.projectId),
              <Status value={grant.status} />,
              ...(canManage
                ? [
                    grant.status === 'active' && (
                      <div className="row-actions">
                        <ControlButton className="btn" onClick={() => open(grant)}>
                          Изменить
                        </ControlButton>
                        <ControlButton
                          className="btn danger"
                          disabled={revoke.busy}
                          onClick={async () => {
                            if (await confirmAction('Отозвать назначение?'))
                              void revoke.run('/memberships/' + encodeURIComponent(grant.id), {
                                method: 'DELETE',
                              })
                          }}
                        >
                          Отозвать
                        </ControlButton>
                      </div>
                    ),
                  ]
                : []),
            ])}
          />
        ) : (
          <Empty>Роли ещё не назначены.</Empty>
        ))}
      {editing && canManage && (
        <EditorDialog
          title={editing === 'new' ? 'Назначить роль' : 'Изменить назначение'}
          close={() => setEditing(null)}
          busy={command.busy}
        >
          <form
            className="form"
            onSubmit={async (event) => {
              event.preventDefault()
              const path =
                '/memberships' + (editing === 'new' ? '' : '/' + encodeURIComponent(editing.id))
              if (
                await command.run(path, {
                  method: editing === 'new' ? 'POST' : 'PUT',
                  body: {
                    userId,
                    roleId,
                    scope:
                      scope === 'project' ? { type: scope, projectId: project } : { type: scope },
                  },
                })
              )
                setEditing(null)
            }}
          >
            <ScopeFields
              roles={roles}
              roleId={roleId}
              setRoleId={setRoleId}
              scope={scope}
              setScope={setScope}
              project={project}
              setProject={setProject}
            />
            {command.error && (
              <p role="alert" className="text-red">
                {command.error.message}
              </p>
            )}
            <div className="row-actions">
              <ControlButton
                type="button"
                className="btn"
                disabled={command.busy}
                onClick={() => setEditing(null)}
              >
                Отмена
              </ControlButton>
              <Submit busy={command.busy}>Сохранить</Submit>
            </div>
          </form>
        </EditorDialog>
      )}
    </Panel>
  )
}
