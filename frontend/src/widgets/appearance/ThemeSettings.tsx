import { useUnit } from 'effector-react'
import { Check, Leaf, Moon, Snowflake } from 'lucide-react'
import { $theme, themes, themeSelected } from '../../entities/appearance/model'
import { Panel } from '../../shared/ui'

const icons = { olive: Leaf, plum: Moon, holiday: Snowflake }
export function ThemeSettings() {
  const selected = useUnit($theme)
  return (
    <Panel title="Тема интерфейса">
      <fieldset className="theme-settings">
        <legend>Выберите оформление</legend>
        <p className="subtitle">Применяется сразу и сохраняется в этом браузере.</p>
        <div className="theme-options">
          {themes.map((theme) => {
            const Icon = icons[theme.id]
            return (
              <label className="theme-option" key={theme.id} data-choice={theme.id}>
                <input
                  type="radio"
                  name="appearance"
                  value={theme.id}
                  checked={selected === theme.id}
                  onChange={() => themeSelected(theme.id)}
                />
                <span className="theme-preview" aria-hidden="true">
                  <span className="theme-preview-sidebar">
                    <Icon size={16} />
                    <i />
                    <i />
                    <i />
                  </span>
                  <span className="theme-preview-content">
                    <i />
                    <span>
                      <i />
                      <i />
                    </span>
                    <b />
                  </span>
                </span>
                <span className="theme-option-caption">
                  <Icon size={17} aria-hidden="true" />
                  <strong>{theme.name}</strong>
                  {selected === theme.id && <Check size={16} aria-hidden="true" />}
                </span>
                <span className="theme-option-description">{theme.description}</span>
              </label>
            )
          })}
        </div>
      </fieldset>
    </Panel>
  )
}
