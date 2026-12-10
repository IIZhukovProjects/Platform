import { ButtonAnchor, ControlInput, ControlSelect } from '../../shared/ui/controls'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import { useResource } from '../../shared/api/model'
import { type Vps, type Envelope, values } from '../../shared/api/types'
import { useOperation } from '../../entities/operation/ui'
import { Link } from 'react-router-dom'
import { Field, ErrorNotice, Status } from '../../shared/ui'
import type { Placement } from '../../entities/observability/types'
export function useZoneRights() {
  const session = useUnit($session)
  return allows(session, 'observability.zone.manage', [])
}
export function useZoneRead() {
  const session = useUnit($session)
  return (
    allows(session, 'observability.zone.read', []) ||
    allows(session, 'observability.zone.manage', [])
  )
}
export function GrafanaLink({ url }: { url?: string | null }) {
  return url ? (
    <ButtonAnchor
      className="btn"
      href={url + '/login/generic_oauth'}
      target="_blank"
      rel="noreferrer"
    >
      Открыть Grafana
    </ButtonAnchor>
  ) : null
}
export function useReadyHosts(enabled = true) {
  const query = useResource<Envelope<Vps>>(enabled ? '/vps' : null)
  return {
    ...query,
    hosts: values(query.data, 'vps').filter(
      (v) => v.preparationState === 'ready' && !!v.addresses.privateIpv4,
    ),
  }
}
export function PlacementFields({
  value,
  onChange,
  excluded = [],
  label,
}: {
  value: Placement
  onChange: (p: Placement) => void
  excluded?: string[]
  label: string
}) {
  const query = useReadyHosts()
  return (
    <fieldset className="obs-placement">
      <legend>{label}</legend>
      <Field label="VPS">
        <ControlSelect
          required
          value={value.vpsId}
          onChange={(e) => onChange({ ...value, vpsId: e.target.value })}
        >
          <option value="">Выберите ready VPS в mesh</option>
          {query.hosts
            .filter((v) => !excluded.includes(v.id))
            .map((v) => (
              <option value={v.id} key={v.id}>
                {v.name}
              </option>
            ))}
        </ControlSelect>
      </Field>
      <Field
        label="Домен отказа"
        hint="Операторское имя площадки. Строчные латинские буквы, цифры и дефис."
      >
        <ControlInput
          required
          maxLength={63}
          pattern="[a-z0-9][a-z0-9\-]{0,62}"
          value={value.failureDomain}
          onChange={(e) => onChange({ ...value, failureDomain: e.target.value })}
        />
      </Field>
      <ErrorNotice error={query.error} retry={query.reload} />
      {!query.loading && !query.hosts.filter((v) => !excluded.includes(v.id)).length && (
        <p className="form-hint">Нет доступных ready VPS в mesh для этого размещения.</p>
      )}
    </fieldset>
  )
}
export function OperationState({ id, inlineError }: { id: string; inlineError?: boolean }) {
  const session = useUnit($session)
  if (!allows(session, 'vps.operations.read'))
    return (
      <div className="obs-operation">
        <span>Операция {id}</span>
        <small className="secondary">Подробности требуют vps.operations.read.</small>
      </div>
    )
  return <ReadableOperation id={id} inlineError={inlineError} />
}
function ReadableOperation({ id, inlineError }: { id: string; inlineError?: boolean }) {
  const query = useOperation(id)
  return (
    <div className="obs-operation">
      <Link className="text-link" to={'/operations/' + encodeURIComponent(id)}>
        Операция {id}
      </Link>
      {query.op && <Status value={query.op.status} />}
      <ErrorNotice error={query.error} retry={query.reload} />
      {query.op?.error &&
        (inlineError ? (
          <p className="text-red" role="status">
            {query.op.error.message}
          </p>
        ) : (
          <ErrorNotice error={new Error(query.op.error.message)} />
        ))}
    </div>
  )
}
