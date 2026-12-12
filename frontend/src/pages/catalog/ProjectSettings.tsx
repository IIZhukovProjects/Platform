import { JsonEditor, JsonTokens } from '../../shared/ui/JsonCode'
import { useState } from 'react'
import { Button, Icon, Tooltip } from '@gravity-ui/uikit'
import { Pencil, Check, Xmark } from '@gravity-ui/icons'
import type { Project } from '../../entities/catalog/types'
import { ControlInput, ControlTextarea } from '../../shared/ui/controls'
import { ErrorNotice, Panel, useCommand } from '../../shared/ui'

export function ProjectSettings({
  project,
  canEdit,
  onReload,
}: {
  project: Project
  canEdit: boolean
  onReload: () => void
}) {
  const [snapshot, setSnapshot] = useState<Project | null>(null)
  const [draft, setDraft] = useState({ name: '', slug: '', description: '', labels: '{}' })
  const cmd = useCommand()
  const begin = () => {
    setSnapshot(project)
    setDraft({
      name: project.name,
      slug: project.slug,
      description: project.description,
      labels: JSON.stringify(project.labels),
    })
  }
  const rows = [
    { key: 'name', label: 'Название', value: project.name, maxLength: 256 },
    { key: 'slug', label: 'Slug', value: project.slug, maxLength: 80 },
    {
      key: 'description',
      label: 'Описание',
      value: project.description,
      maxLength: 10000,
      multiline: true,
    },
    { key: 'id', label: 'ID проекта', value: project.id },
    { key: 'labels', label: 'Метки', value: JSON.stringify(project.labels), multiline: true },
    { key: 'revision', label: 'Revision', value: String(project.revision) },
  ]
  return (
    <form
      className="project-settings-form"
      onSubmit={async (event) => {
        event.preventDefault()
        if (!snapshot) return
        const result = await cmd.run('/projects/' + encodeURIComponent(project.id), {
          method: 'PATCH',
          revision: snapshot.revision,
          body: { ...draft, labels: JSON.parse(draft.labels) },
        })
        if (result) {
          setSnapshot(null)
          onReload()
        }
      }}
    >
      <Panel
        title="Параметры проекта"
        action={
          canEdit && (
            <div className="project-settings-actions desktop-control">
              {snapshot ? (
                <>
                  <Tooltip content="Отменить">
                    <Button
                      view="flat-secondary"
                      type="button"
                      aria-label="Отменить изменения"
                      disabled={cmd.busy}
                      onClick={() => setSnapshot(null)}
                    >
                      <Icon data={Xmark} size={16} />
                    </Button>
                  </Tooltip>
                  <Tooltip content="Сохранить">
                    <Button
                      view="action"
                      type="submit"
                      aria-label="Сохранить изменения"
                      loading={cmd.busy}
                    >
                      <Icon data={Check} size={16} />
                    </Button>
                  </Tooltip>
                </>
              ) : (
                <Tooltip content="Редактировать">
                  <Button
                    view="flat-secondary"
                    type="button"
                    aria-label="Редактировать проект"
                    onClick={begin}
                  >
                    <Icon data={Pencil} size={16} />
                  </Button>
                </Tooltip>
              )}
            </div>
          )
        }
      >
        <div className="project-settings-rows">
          {rows.map((row) => {
            const editable = row.key in draft
            const key = row.key as keyof typeof draft
            return (
              <div className="project-settings-row" key={row.key}>
                <label htmlFor={'project-setting-' + row.key}>{row.label}</label>
                <div className="project-settings-value">
                  {snapshot && editable ? (
                    key === 'labels' ? (
                      <JsonEditor
                        id="project-setting-labels"
                        value={draft.labels}
                        rows={1}
                        disabled={cmd.busy}
                        onChange={(event) => {
                          const input = event.target
                          try {
                            const labels = JSON.parse(input.value)
                            if (
                              !labels ||
                              typeof labels !== 'object' ||
                              Array.isArray(labels) ||
                              Object.values(labels).some((value) => typeof value !== 'string')
                            )
                              throw new Error()
                            input.setCustomValidity('')
                          } catch {
                            input.setCustomValidity('Введите JSON-объект со строковыми значениями.')
                          }
                          setDraft({ ...draft, labels: input.value })
                        }}
                      />
                    ) : row.multiline ? (
                      <div className="project-inline-textarea">
                        <span aria-hidden="true">{draft[key] || ' '}</span>
                        <ControlTextarea
                          id={'project-setting-' + row.key}
                          aria-label={row.label}
                          value={draft[key]}
                          maxLength={row.maxLength}
                          rows={1}
                          disabled={cmd.busy}
                          onChange={(event) => setDraft({ ...draft, [key]: event.target.value })}
                        />
                      </div>
                    ) : (
                      <ControlInput
                        id={'project-setting-' + row.key}
                        aria-label={row.label}
                        autoFocus={key === 'name'}
                        required
                        maxLength={row.maxLength}
                        pattern={key === 'slug' ? '[\\p{L}\\p{N}_\\-]+' : undefined}
                        value={draft[key]}
                        disabled={cmd.busy}
                        onChange={(event) => setDraft({ ...draft, [key]: event.target.value })}
                      />
                    )
                  ) : (
                    <span className={'project-settings-read' + (row.key === 'id' ? ' mono' : '')}>
                      {row.key === 'labels' ? <JsonTokens text={row.value} /> : row.value || '—'}
                    </span>
                  )}
                </div>
              </div>
            )
          })}
        </div>
        <ErrorNotice
          error={cmd.error}
          retry={() => {
            setSnapshot(null)
            onReload()
          }}
        />
      </Panel>
    </form>
  )
}
