import { useEffect } from 'react'
import type { ApiError } from '../api/client'

type Control = HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement

function isControl(target: unknown): target is Control {
  return (
    target instanceof HTMLInputElement ||
    target instanceof HTMLSelectElement ||
    target instanceof HTMLTextAreaElement
  )
}

function setFieldError(control: Control, message: string) {
  const field = control.closest('.field')?.querySelector<HTMLElement>('[data-field-error]')
  const description = new Set(
    control.getAttribute('aria-describedby')?.split(/\s+/).filter(Boolean),
  )
  if (field) {
    field.textContent = message
    if (message) description.add(field.id)
    else description.delete(field.id)
    if (description.size) control.setAttribute('aria-describedby', [...description].join(' '))
    else control.removeAttribute('aria-describedby')
  }
  if (message) control.setAttribute('aria-invalid', 'true')
  else control.removeAttribute('aria-invalid')
}

function inputError(control: Control) {
  const validity = control.validity
  if (validity.customError) return control.validationMessage
  if (validity.valueMissing) return 'Заполните это поле.'
  if (validity.badInput) return 'Введите число.'
  if (validity.typeMismatch && control.type === 'email') return 'Введите корректный email.'
  if (validity.typeMismatch && control.type === 'url')
    return 'Введите полный URL, включая протокол.'
  if (validity.patternMismatch) return control.title || 'Проверьте формат значения.'
  return control.validationMessage
}

const aliases: Record<string, string> = {
  expectedFingerprint: 'fingerprint',
  privateKey: 'credential',
  labelsJson: 'labels',
}

export function showServerErrors(
  form: HTMLFormElement | null | undefined,
  fields: ApiError['fields'],
) {
  if (!form || !fields.length) return
  const controls = Array.from(form.elements).filter(isControl)
  let first: Control | undefined
  for (const field of fields) {
    const path = field.path?.replace(/^(body|query)\./, '')
    if (!path) continue
    const name = path.split('.').at(-1)!
    const control =
      controls.find((input) => input.name === path || input.dataset.fieldPath === path) ??
      controls.find((input) => input.name === name || input.name === aliases[name])
    if (!control) continue
    setFieldError(control, field.message)
    first ??= control
  }
  if (first && form.contains(document.activeElement)) first.focus()
}

export function FormValidation() {
  useEffect(() => {
    function invalid(event: Event) {
      if (isControl(event.target)) setFieldError(event.target, inputError(event.target))
    }
    function edit(event: Event) {
      const control = event.target
      if (isControl(control) && control.hasAttribute('aria-invalid')) {
        setFieldError(control, control.validity.valid ? '' : inputError(control))
      }
    }
    document.addEventListener('invalid', invalid, true)
    document.addEventListener('input', edit)
    document.addEventListener('change', edit)
    return () => {
      document.removeEventListener('invalid', invalid, true)
      document.removeEventListener('input', edit)
      document.removeEventListener('change', edit)
    }
  }, [])
  return null
}
