import { Label } from '@gravity-ui/uikit'
import { AlertCircle, ArrowRight, Check, Circle, LoaderCircle } from 'lucide-react'
import { date } from '../../shared/ui'
import {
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
  failed: 'Ошибка',
  running: 'Выполняется',
  succeeded: 'Завершено',
  interrupted: 'Прервано',
  unknown: 'Статус неизвестен',
}
function stepStatus(step: DeliveryStep, operation: DeliveryOperation) {
  return step.status === 'running' && !isDeliveryRunning(operation) ? 'interrupted' : step.status
}
function groupStatus(steps: DeliveryStep[], operation: DeliveryOperation) {
  const statuses = new Set(steps.map((step) => stepStatus(step, operation)))
  if (statuses.has('failed')) return 'failed'
  if (statuses.has('running')) return 'running'
  if (statuses.has('interrupted')) return 'interrupted'
  return statuses.size === 1 ? [...statuses][0] : 'unknown'
}
function StepStatus({ value }: { value: string }) {
  if (value === 'interrupted')
    return (
      <Label size="xs" theme="normal">
        Прервано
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
  const [kind, ...detail] = step.name.split('/')
  const status = stepStatus(step, operation)
  const host = step.request?.vpsId
  const suffix = grouped && placementSteps.has(kind) ? '' : detail.join(' / ')
  return (
    <li className={'delivery-step-row ' + status}>
      <Marker status={status} />
      <span>
        <strong>{stepNames[kind] ?? kind}</strong>
        {(suffix || host) && <small>{[suffix, host].filter(Boolean).join(' · ')}</small>}
      </span>
      <StepStatus value={status} />
      <time title={date(step.startedAt)}>
        {status === 'interrupted' ? '—' : elapsed(step.startedAt, step.finishedAt)}
      </time>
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
  const allPhases = splitPhases(operation)
  const phases = component
    ? allPhases.flatMap((phase) => {
        const units = phase.units.filter((unit) => unit.component === component)
        return units.length ? [{ ...phase, units }] : []
      })
    : allPhases

  if (!phases.length)
    return (
      <p className="delivery-pipeline-empty">
        {component
          ? 'В этой операции пока нет шагов для выбранного сервиса.'
          : isDeliveryRunning(operation)
            ? 'Ожидает выполнения'
            : 'Шаги не записаны'}
      </p>
    )

  const latestPhaseId = allPhases.at(-1)?.id
  const phaseStatus = (phase: Phase) => {
    const status = groupStatus(
      phase.units.flatMap((unit) => unit.steps),
      operation,
    )
    return !component &&
      status === 'succeeded' &&
      latestPhaseId === phase.id &&
      isDeliveryRunning(operation)
      ? 'running'
      : status
  }
  const startIndex = phases.findIndex((phase) =>
    phase.units.some((unit) => unit.steps.some((step) => step.status === 'failed')),
  )
  const runningIndex = phases.findIndex((phase) =>
    phase.units.some((unit) => unit.steps.some((step) => step.status === 'running')),
  )
  const expandedIndex =
    startIndex >= 0
      ? startIndex
      : runningIndex >= 0
        ? runningIndex
        : component
          ? 0
          : phases.length - 1

  const visibleSteps = phases.flatMap((phase) => phase.units.flatMap((unit) => unit.steps))
  const focused =
    visibleSteps.find((step) => step.status === 'failed') ??
    visibleSteps.find((step) => stepStatus(step, operation) === 'running')
  const [focusedKind = '', focusedComponent, focusedReplica] = focused?.name.split('/') ?? []

  return (
    <div className="delivery-pipeline">
      {focused && (
        <div className={'delivery-pipeline-focus ' + focused.status}>
          <Marker status={focused.status} />
          <span>
            <strong>{stepNames[focusedKind] ?? focusedKind}</strong>
            {deliveryStepComponent(focused) && ' · ' + focusedComponent}
            {focusedReplica &&
              placementSteps.has(focusedKind) &&
              /^[0-9]+$/.test(focusedReplica) &&
              ' · реплика ' + (Number(focusedReplica) + 1)}
          </span>
        </div>
      )}
      <ol className="delivery-pipeline-rail" aria-label="Этапы операции">
        {phases.map((phase, index) => {
          const status = phaseStatus(phase)
          return (
            <li key={phase.id}>
              <a
                href={'#pipeline-' + operation.id + '-' + phase.id}
                onClick={(event) => {
                  const target = document.getElementById(event.currentTarget.hash.slice(1))
                  if (target instanceof HTMLDetailsElement) target.open = true
                }}
              >
                <Marker status={status} />
                <span>
                  <strong>{phaseLabels[phase.key]}</strong>
                  <small>{labels[status] ?? status}</small>
                </span>
              </a>
              {index < phases.length - 1 && (
                <ArrowRight className="delivery-pipeline-arrow" size={15} aria-hidden="true" />
              )}
            </li>
          )
        })}
      </ol>
      <div className="delivery-pipeline-details">
        {phases.map((phase, index) => {
          const status = phaseStatus(phase)
          return (
            <details
              key={phase.id + ':' + (index === expandedIndex)}
              id={'pipeline-' + operation.id + '-' + phase.id}
              open={index === expandedIndex}
            >
              <summary>
                <span>{phaseLabels[phase.key]}</span>
                <StepStatus value={status} />
              </summary>
              {phase.units.map((unit, i) => {
                const expanded =
                  !!component ||
                  unit.steps.some((step) =>
                    ['failed', 'running'].includes(stepStatus(step, operation)),
                  )
                const rows = (
                  <ul>
                    {unit.steps.map((step, index) => (
                      <StepRow
                        key={step.name + ':' + index}
                        step={step}
                        operation={operation}
                        grouped={!!unit.name}
                      />
                    ))}
                  </ul>
                )
                return unit.name ? (
                  <details
                    key={i + ':' + expanded}
                    className="delivery-pipeline-unit"
                    open={expanded}
                  >
                    <summary>
                      <span>{unit.name}</span>
                      <StepStatus value={groupStatus(unit.steps, operation)} />
                    </summary>
                    {rows}
                  </details>
                ) : (
                  <div key={i}>{rows}</div>
                )
              })}
            </details>
          )
        })}
      </div>
    </div>
  )
}
