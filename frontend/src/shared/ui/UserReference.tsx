import { useUnit } from 'effector-react'
import { Link } from 'react-router-dom'
import { $session, allows } from '../../entities/session/model'
import { useResource } from '../api/model'
import type { User } from '../api/types'

/** Resolve only identities the current session is allowed to read. Shared API cache
 * deduplicates authors repeated in revision and audit tables. */
export function UserReference({ id }: { id: string | null | undefined }) {
  const session = useUnit($session)
  const self = Boolean(id && session?.user.id === id)
  const canRead = allows(session, 'identity.users.read', [])
  const user = useResource<User>(id && !self && canRead ? '/users/' + encodeURIComponent(id) : null)
  const identity = self ? session?.user : user.data
  if (!id) return <span className="secondary">—</span>
  const label = identity?.name || identity?.login || id
  if (self || (canRead && identity))
    return <Link to={canRead ? '/users/' + encodeURIComponent(id) : '/profile'}>{label}</Link>
  return <span>{label}</span>
}
