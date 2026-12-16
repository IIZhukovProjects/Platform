import { useEffect, useState } from 'react'
import './pipeline.css'
import { StepLogs } from './StepLogs'
import { Label } from '@gravity-ui/uikit'
import {
  AlertCircle,
  ArrowRight,
  Check,
  Circle,
  LoaderCircle,
  Clock,
  ChevronDown,
} from 'lucide-react'
import { Busy, date } from '../../shared/ui'
import {
  deliveryKinds,
  deliveryStepComponent,
  isDeliveryRunning,
  type DeliveryOperation,
  type DeliveryStep,
} from '../../entities/delivery/types'
import { DeliveryStatus, elapsed } from './Shared'

const stepNames: Record<string, string> = {
  checkout: 'Получение исходников',
  toolchain: 'Подготовка codegen',
  validate: 'Проверка манифестов',
  generate: 'Генерация кода',
  tests: 'Тесты',
  build: 'Сборка образов',
  publish: 'Публикация образов',
  manifest: 'Подготовка манифеста релиза',
  release: 'Сохранение релиза',
  'verify-agent-capabilities': 'Проверка агентов VPS',
  'prepare-rollout': 'Подготовка выкладки',
  'private-gateway': 'Внутренний ingress',
  resource: 'Подготовка ресурсов',
  observability: 'Доступ к observability',
  configuration: 'Подготовка конфигурации',
  migrate: 'Миграция',
  initialize: 'Инициализация',
  start: 'Запуск реплики',
  readiness: 'Проверка готовности',
  'route-replica': 'Подключение к маршрутам',
  'route-cutover': 'Финальное переключение маршрутов',
  retire: 'Остановка старой реплики',
  'remove-retired': 'Удаление старой реплики',
  'retire-credentials': 'Отзыв прежних доступов',
  restore: 'Восстановление реплики',
  discard: 'Удаление новой реплики',
  'restore-environment': 'Восстановление окружения',
  'remove-public-routes': 'Удаление публичных маршрутов',
  stop: 'Остановка реплики',
  'remove-private-dns': 'Удаление внутреннего DNS',
  'stop-private-gateway': 'Остановка внутреннего ingress',
  'revoke-runtime-credentials': 'Отзыв runtime-доступов',
  'deactivate-environment': 'Снятие окружения с эксплуатации',
  'verify-runtime-removal': 'Проверка удаления контейнеров',
}

const phaseLabels: Record<string, string> = {
  source: 'Исходники',
  checks: 'Проверки',
  images: 'Образы',
  release: 'Релиз',
  prepare: 'Подготовка',
  migrations: 'Миграции',
  replicas: 'Раскатка реплик',
  cutover: 'Переключение',
  cleanup: 'Завершение',
  recovery: 'Возврат окружения',
  other: 'Дополнительные шаги',
}
const buildPhases: Record<string, string> = {
  checkout: 'source',
  toolchain: 'source',
  validate: 'checks',
  generate: 'checks',
  tests: 'checks',
  build: 'images',
  publish: 'images',
  manifest: 'release',
  release: 'release',
}
const rolloutPhases: Record<string, string> = {
  'verify-agent-capabilities': 'prepare',
  'prepare-rollout': 'prepare',
  'private-gateway': 'prepare',
  resource: 'prepare',
  observability: 'prepare',
  configuration: 'prepare',
  migrate: 'migrations',
  initialize: 'migrations',
  start: 'replicas',
  readiness: 'replicas',
  'route-replica': 'replicas',
  'route-cutover': 'cutover',
  retire: 'cleanup',
  'remove-retired': 'cleanup',
  'retire-credentials': 'cleanup',
  restore: 'recovery',
  discard: 'recovery',
  'restore-environment': 'recovery',
}

type Unit = { name?: string; component?: string; steps: DeliveryStep[] }
type Phase = { key: string; id: string; units: Unit[] }
const placementSteps = new Set(['start', 'readiness', 'route-replica'])

function splitPhases(operation: DeliveryOperation) {
  const phases: Phase[] = []
  for (const step of operation.steps) {
    const [kind, component, ordinal] = step.name.split('/')
    const lastPhase = phases.at(-1)
    const prev = lastPhase?.units.at(-1)
    const attachedToPlacement = kind === 'retire' && lastPhase?.key === 'replicas' && !!prev?.name
    const phaseKey =
      operation.kind === 'build'
        ? (buildPhases[kind] ?? 'other')
        : attachedToPlacement
          ? 'replicas'
          : (rolloutPhases[kind] ?? 'other')
    const phase =
      lastPhase?.key === phaseKey
        ? lastPhase
        : { key: phaseKey, id: phaseKey + '-' + phases.length, units: [] }
    if (phase !== lastPhase) phases.push(phase)

    const name =
      placementSteps.has(kind) && component && ordinal !== undefined
        ? component + ' · реплика ' + (/^[0-9]+$/.test(ordinal) ? Number(ordinal) + 1 : ordinal)
        : undefined
    const unit = phase.units.at(-1)
    if ((name && unit?.name === name) || (attachedToPlacement && unit)) {
      unit.steps.push(step)
    } else {
      phase.units.push({ name, component: deliveryStepComponent(step), steps: [step] })
    }
  }
  return phases
}

const labels: Record<string, string> = {
  queued: 'Ожидает',
  pending: 'Ожидает',
  skipped: 'Пропущено',
  cancelled: 'Отменено',
  failed: 'Ошибка',
  running: 'Выполняется',
  succeeded: 'Завершено',
  interrupted: 'Прервано',
  unknown: 'Статус неизвестен',
  not_run: 'Не выполнялся',
  needs_attention: 'Требуется внимание',
}
function stepStatus(step: DeliveryStep, operation: DeliveryOperation) {
  if (!isDeliveryRunning(operation)) {
    if (step.status === 'running') return 'interrupted'
    if (['queued', 'pending'].includes(step.status)) return 'not_run'
  }
  return step.status
}
function groupStatus(steps: DeliveryStep[], operation: DeliveryOperation) {
  const statuses = new Set(steps.map((step) => stepStatus(step, operation)))
  if (statuses.has('failed')) return 'failed'
  if (statuses.has('running')) return 'running'
  if (statuses.has('interrupted')) return 'interrupted'
  if (statuses.has('not_run')) return 'not_run'
  if ([...statuses].some((status) => ['queued', 'pending'].includes(status))) return 'queued'
  if ([...statuses].every((status) => ['succeeded', 'skipped'].includes(status))) return 'succeeded'
  return statuses.size === 1 ? [...statuses][0] : 'unknown'
}
function StepStatus({ value }: { value: string }) {
  if (value === 'interrupted' || value === 'not_run')
    return (
      <Label size="xs" theme="normal">
        {labels[value]}
      </Label>
    )
  return <DeliveryStatus value={value} />
}
function Marker({ status }: { status: string }) {
  const Icon =
    status === 'succeeded'
      ? Check
      : status === 'failed'
        ? AlertCircle
        : status === 'running'
          ? LoaderCircle
          : ['queued', 'pending'].includes(status)
            ? Clock
            : Circle
  return (
    <span className={'delivery-pipeline-marker ' + status}>
      <Icon size={15} className={status === 'running' ? 'spin' : undefined} aria-hidden="true" />
    </span>
  )
}
function StepRow({
  step,
  operation,
  grouped,
}: {
  step: DeliveryStep
  operation: DeliveryOperation
  grouped: boolean
}) {
  const [open, setOpen] = useState(() => stepStatus(step, operation) === 'failed')
  const [kind, ...detail] = step.name.split('/')
  const status = stepStatus(step, operation)
  const host = step.request?.vpsId
  const suffix = grouped && placementSteps.has(kind) ? '' : detail.join(' / ')
  return (
    <li className="pipeline-step-item">
      <details
        className={'pipeline-step-details ' + status}
        onToggle={(event) => setOpen(event.currentTarget.open)}
        open={status === 'failed' ? true : undefined}
      >
        <summary className={'delivery-step-row ' + status}>
          <Marker status={status} />
          <span>
            <strong>{stepNames[kind] ?? kind}</strong>
            {(suffix || host) && <small>{[suffix, host].filter(Boolean).join(' · ')}</small>}
          </span>
          <StepStatus value={status} />
          <time title={date(step.startedAt)}>
            {['interrupted', 'queued', 'pending', 'not_run'].includes(status)
              ? '—'
              : elapsed(step.startedAt || undefined, step.finishedAt)}
          </time>
          <ChevronDown size={16} className="pipeline-step-chevron" aria-hidden="true" />
        </summary>
        <div className="pipeline-step-output">
          {step.error?.message && <p role="alert">{step.error.message}</p>}
          {step.exitCode != null && <p className="secondary">Код завершения: {step.exitCode}</p>}
          {step.stepId && step.log?.available ? (
            open ? (
              <StepLogs
                key={operation.applicationId + ':' + operation.id + ':' + step.stepId}
                applicationId={operation.applicationId}
                operationId={operation.id}
                stepId={step.stepId}
              />
            ) : (
              <Busy />
            )
          ) : (
            <p className="secondary">
              {['queued', 'pending', 'not_run'].includes(status)
                ? 'Шаг ещё не выполнялся.'
                : 'Для этой операции журнал шага недоступен.'}
            </p>
          )}
        </div>
      </details>
    </li>
  )
}

export function Pipeline({
  operation,
  component,
}: {
  operation: DeliveryOperation
  component?: string
}) {
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [, tick] = useState(0)
  const active = isDeliveryRunning(operation)
  useEffect(() => {
    if (!active) return
    const timer = setInterval(() => tick((value) => value + 1), 1000)
    return () => clearInterval(timer)
  }, [active])
  useEffect(() => setSelectedId(null), [operation.id, component])
  const allPhases = splitPhases(operation)
  const phases = component
    ? allPhases.flatMap((phase) => {
        const units = phase.units.filter((unit) => unit.component === component)
        return units.length ? [{ ...phase, units }] : []
      })
    : allPhases

  if (!phases.length)
    return (
      <div className="pipeline-view">
        <div className="pipeline-summary">
          <div className="pipeline-summary-title">
            <Marker status={active ? 'queued' : operation.status} />
            <div>
              <strong>
                {active ? 'Ожидание первого шага' : (labels[operation.status] ?? operation.status)}
              </strong>
              <span>
                {component
                  ? 'Шагов для выбранного сервиса пока нет.'
                  : active
                    ? 'Граф появится после начала выполнения.'
                    : 'Шаги операции не записаны.'}
              </span>
            </div>
          </div>
        </div>
      </div>
    )

  const steps = phases.flatMap((phase) => phase.units.flatMap((unit) => unit.steps))
  const complete = steps.filter((step) =>
    ['succeeded', 'skipped'].includes(stepStatus(step, operation)),
  ).length
  const running = steps.filter((step) => stepStatus(step, operation) === 'running').length
  const waiting = steps.filter((step) =>
    ['queued', 'pending'].includes(stepStatus(step, operation)),
  ).length
  const failed = steps.filter((step) => stepStatus(step, operation) === 'failed').length
  const phaseState = (phase: Phase) =>
    groupStatus(
      phase.units.flatMap((unit) => unit.steps),
      operation,
    )
  const focus =
    phases.find((phase) => phaseState(phase) === 'failed') ??
    phases.find((phase) => phaseState(phase) === 'running') ??
    phases.at(-1)!
  const selected = phases.find((phase) => phase.id === selectedId) ?? focus
  const percent = Math.round((complete / steps.length) * 100)
  const operationName = deliveryKinds[operation.kind]
  return (
    <div className="pipeline-view">
      <div className="pipeline-summary">
        <div className="pipeline-summary-title">
          <Marker status={active ? 'running' : operation.status} />
          <div>
            <strong>
              {active
                ? operation.status === 'queued'
                  ? 'Ожидает запуска'
                  : operationName + ' выполняется'
                : (labels[operation.status] ?? operation.status)}
            </strong>
            <span>
              Готово {complete} из {steps.length} {active ? 'известных шагов' : 'шагов'}
            </span>
          </div>
        </div>
        <dl className="pipeline-counters">
          <div>
            <dt>Готово</dt>
            <dd>{complete}</dd>
          </div>
          {running > 0 && (
            <div>
              <dt>В работе</dt>
              <dd>{running}</dd>
            </div>
          )}
          {waiting > 0 && (
            <div>
              <dt>Ожидают</dt>
              <dd>{waiting}</dd>
            </div>
          )}
          {failed > 0 && (
            <div className="pipeline-counter-error">
              <dt>Ошибки</dt>
              <dd>{failed}</dd>
            </div>
          )}
          <div>
            <dt>Длительность</dt>
            <dd>{elapsed(operation.startedAt, active ? undefined : operation.finishedAt)}</dd>
          </div>
        </dl>
      </div>
      <div
        className="pipeline-progress-track"
        aria-label="Прогресс записанных шагов"
        role="progressbar"
        aria-valuemin={0}
        aria-valuemax={steps.length}
        aria-valuenow={complete}
        aria-valuetext={`${complete} из ${steps.length} записанных шагов готовы`}
      >
        <span style={{ width: percent + '%' }} data-failed={failed > 0} />
      </div>
      {active && (
        <div className="pipeline-live-note">
          <span className="pipeline-live-dot" />
          Обновляется автоматически<span>Оставшееся время пока неизвестно</span>
        </div>
      )}
      <div className="pipeline-canvas" aria-label="Граф пайплайна">
        <ol
          className="pipeline-graph"
          style={{ gridTemplateColumns: `repeat(${phases.length}, minmax(200px, 1fr))` }}
        >
          {phases.map((phase, index) => {
            const status = phaseState(phase),
              phaseSteps = phase.units.flatMap((unit) => unit.steps)
            const done = phaseSteps.filter((step) =>
              ['succeeded', 'skipped'].includes(step.status),
            ).length
            return (
              <li className="pipeline-column" key={phase.id} data-status={status}>
                <button
                  type="button"
                  className="pipeline-node"
                  data-status={status}
                  aria-pressed={selected.id === phase.id}
                  onClick={() => setSelectedId(phase.id)}
                >
                  <span className="pipeline-node-top">
                    <span className="pipeline-node-number">
                      {String(index + 1).padStart(2, '0')}
                    </span>
                    <Marker status={status} />
                  </span>
                  <strong>{phaseLabels[phase.key]}</strong>
                  <span className="pipeline-node-state">
                    {labels[status] ?? status}
                    <span>
                      {done}/{phaseSteps.length}
                    </span>
                  </span>
                </button>
                {index < phases.length - 1 && (
                  <span className="pipeline-edge" aria-hidden="true">
                    <ArrowRight size={18} />
                  </span>
                )}
                <ul className="pipeline-branches">
                  {[
                    ...phase.units.filter((unit) =>
                      ['running', 'failed'].includes(groupStatus(unit.steps, operation)),
                    ),
                    ...phase.units.filter(
                      (unit) => !['running', 'failed'].includes(groupStatus(unit.steps, operation)),
                    ),
                  ]
                    .slice(0, 3)
                    .sort((a, b) => phase.units.indexOf(a) - phase.units.indexOf(b))
                    .map((unit, i) => {
                      const unitStatus = groupStatus(unit.steps, operation),
                        first = unit.steps[0]
                      const kind = first.name.split('/')[0]
                      return (
                        <li key={i}>
                          <button
                            type="button"
                            onClick={() => setSelectedId(phase.id)}
                            className="pipeline-unit-node"
                            data-status={unitStatus}
                          >
                            <Marker status={unitStatus} />
                            <span>
                              <strong>
                                {unit.name ??
                                  (unit.component
                                    ? unit.component + ' · ' + (stepNames[kind] ?? kind)
                                    : (stepNames[kind] ?? kind))}
                              </strong>
                              <small>
                                {unit.steps.length > 1 ? 'Шагов: ' + unit.steps.length + ' · ' : ''}
                                {['queued', 'pending', 'not_run'].includes(unitStatus)
                                  ? '—'
                                  : elapsed(
                                      first.startedAt || undefined,
                                      unit.steps.at(-1)?.finishedAt,
                                    )}
                              </small>
                            </span>
                          </button>
                        </li>
                      )
                    })}
                </ul>
                {phase.units.length > 3 && (
                  <button
                    className="pipeline-more"
                    type="button"
                    onClick={() => setSelectedId(phase.id)}
                  >
                    Ещё {phase.units.length - 3} · показать <ChevronDown size={13} />
                  </button>
                )}
              </li>
            )
          })}
        </ol>
      </div>
      <section className="pipeline-inspector" aria-label="Шаги выбранного этапа">
        <div className="pipeline-inspector-title">
          <h3>{phaseLabels[selected.key]}</h3>
          <span>{labels[phaseState(selected)] ?? phaseState(selected)}</span>
          {selected.id !== focus.id && (
            <button type="button" onClick={() => setSelectedId(null)}>
              К текущему этапу <ArrowRight size={13} />
            </button>
          )}
        </div>
        {operation.error &&
          selected.units.some((unit) =>
            unit.steps.some((step) => stepStatus(step, operation) === 'failed'),
          ) && (
            <div className="pipeline-operation-error" role="alert">
              <strong>Ошибка операции</strong>
              <p>{operation.error}</p>
            </div>
          )}
        {selected.units.map((unit, index) => (
          <div className="pipeline-inspector-unit" key={index}>
            {unit.name && <h4>{unit.name}</h4>}
            <ul>
              {unit.steps.map((step, i) => (
                <StepRow
                  key={step.name + ':' + i}
                  step={step}
                  operation={operation}
                  grouped={!!unit.name}
                />
              ))}
            </ul>
          </div>
        ))}
      </section>
      {active && (
        <p className="pipeline-plan-note">
          Новые шаги появятся по ходу выполнения. Прогресс показан для уже известных шагов.
        </p>
      )}
    </div>
  )
}
