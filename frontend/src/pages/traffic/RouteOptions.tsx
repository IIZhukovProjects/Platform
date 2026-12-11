import type { HttpMethod, ProxyRoute } from '../../entities/traffic/types'
import { Field } from '../../shared/ui'
import { ControlInput } from '../../shared/ui/controls'

const methods: HttpMethod[] = ['GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS']
export function RouteOptions({
  route,
  onChange,
}: {
  route: ProxyRoute
  onChange: (route: ProxyRoute) => void
}) {
  const patch = (change: Partial<ProxyRoute>) => onChange({ ...route, ...change })
  return (
    <details className="proxy-route-options">
      <summary>Дополнительные параметры</summary>
      <div className="form">
        <ControlInput
          type="checkbox"
          checked={route.stripPrefix ?? false}
          onChange={(event) => patch({ stripPrefix: event.target.checked })}
        >
          Убирать префикс пути перед отправкой сервису
        </ControlInput>
        {route.stripPrefix && !route.pathPrefix.endsWith('/') && (
          <p role="alert" className="text-red">
            Префикс должен заканчиваться на /.
          </p>
        )}
        <ControlInput
          type="checkbox"
          checked={route.retryNonIdempotent ?? false}
          onChange={(event) => patch({ retryNonIdempotent: event.target.checked })}
        >
          Повторять запросы с изменением данных
        </ControlInput>
        <p className="form-hint">
          Повтор может выполнить действие дважды, если сервис уже принял запрос.
        </p>
        <ControlInput
          type="checkbox"
          checked={route.allowedMethods != null}
          onChange={(event) =>
            patch({ allowedMethods: event.target.checked ? ['GET', 'HEAD'] : null })
          }
        >
          Ограничить HTTP-методы
        </ControlInput>
        {route.allowedMethods != null && (
          <fieldset className="proxy-methods">
            <legend>Разрешённые методы</legend>
            {methods.map((method) => (
              <ControlInput
                key={method}
                type="checkbox"
                checked={route.allowedMethods!.includes(method)}
                onChange={(event) =>
                  patch({
                    allowedMethods: event.target.checked
                      ? [...route.allowedMethods!, method]
                      : route.allowedMethods!.filter((value) => value !== method),
                  })
                }
              >
                {method}
              </ControlInput>
            ))}
            <p className="form-hint">GET также разрешает HEAD.</p>
          </fieldset>
        )}
        <div className="form-grid">
          <Field
            label="Максимальный размер запроса, байт"
            hint="От 1 байта до 64 МиБ. Пустое поле — по умолчанию."
          >
            <ControlInput
              type="number"
              min={1}
              max={64 * 1024 ** 2}
              step={1}
              value={route.maxBodyBytes ?? ''}
              onChange={(event) =>
                patch({
                  maxBodyBytes: event.target.value === '' ? null : Number(event.target.value),
                })
              }
            />
          </Field>
          <Field label="Таймаут сервиса, с" hint="От 1 до 300 секунд. Пустое поле — по умолчанию.">
            <ControlInput
              type="number"
              min={1}
              max={300}
              step={1}
              value={route.upstreamTimeoutSeconds ?? ''}
              onChange={(event) =>
                patch({
                  upstreamTimeoutSeconds:
                    event.target.value === '' ? null : Number(event.target.value),
                })
              }
            />
          </Field>
        </div>
      </div>
    </details>
  )
}
