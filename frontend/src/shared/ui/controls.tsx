import {
  Children,
  Fragment,
  isValidElement,
  useEffect,
  useId,
  useRef,
  useState,
  type ButtonHTMLAttributes,
  type InputHTMLAttributes,
  type SelectHTMLAttributes,
  type TextareaHTMLAttributes,
  type ReactElement,
  type ReactNode,
  type ChangeEvent,
  type Ref,
} from 'react'
import { Link, type LinkProps } from 'react-router-dom'
import {
  Button,
  Checkbox,
  Radio,
  Select,
  TextArea,
  TextInput,
  Tooltip,
  type ButtonView,
  type SelectOptionProps,
} from '@gravity-ui/uikit'

function buttonAppearance(className = ''): { view: ButtonView; className: string } {
  const names = new Set(className.split(/\s+/))
  const flat = names.has('text-link') || names.has('icon-button') || !names.has('btn')
  const view: ButtonView = names.has('primary')
    ? 'action'
    : names.has('danger')
      ? flat
        ? 'flat-danger'
        : 'outlined-danger'
      : flat
        ? 'flat'
        : 'outlined'
  return {
    view,
    className:
      'ui-button ' +
      [...names].filter((n) => !['btn', 'primary', 'danger', 'icon-button'].includes(n)).join(' '),
  }
}

function actionText(children: ReactNode): string {
  return Children.toArray(children)
    .map((child) =>
      typeof child === 'string' || typeof child === 'number'
        ? String(child)
        : isValidElement(child)
          ? actionText((child.props as { children?: ReactNode }).children)
          : '',
    )
    .join(' ')
    .replace(/\s+/g, ' ')
    .trim()
}
function actionIcon(children: ReactNode): ReactNode {
  return Children.toArray(children).flatMap((child) => {
    if (!isValidElement(child)) return []
    const nested = (child.props as { children?: ReactNode }).children
    if (typeof child.type === 'string')
      return child.type === 'svg' ? [child] : Children.toArray(actionIcon(nested))
    return nested === undefined ? [child] : Children.toArray(actionIcon(nested))
  })
}
export function ControlButton({
  className,
  children,
  iconOnly = false,
  type = 'submit',
  ...props
}: ButtonHTMLAttributes<HTMLButtonElement> & { iconOnly?: boolean }) {
  const label = props['aria-label'] ?? props.title ?? actionText(children)
  const button = (
    <Button
      {...props}
      title={iconOnly ? undefined : props.title}
      aria-label={iconOnly ? label : props['aria-label']}
      {...buttonAppearance((className ?? '') + (iconOnly ? ' ui-action-icon' : ''))}
      type={type}
      size="m"
    >
      {iconOnly ? actionIcon(children) : children}
    </Button>
  )
  return iconOnly ? (
    <Tooltip content={label} openDelay={150}>
      <span className="ui-action-anchor">{button}</span>
    </Tooltip>
  ) : (
    button
  )
}
export function ButtonLink({
  className,
  children,
  iconOnly = false,
  ...props
}: LinkProps & { iconOnly?: boolean }) {
  const label = props['aria-label'] ?? props.title ?? actionText(children)
  const button = (
    <Button
      component={Link}
      {...props}
      title={iconOnly ? undefined : props.title}
      aria-label={iconOnly ? label : props['aria-label']}
      {...buttonAppearance((className ?? '') + (iconOnly ? ' ui-action-icon' : ''))}
      size="m"
    >
      {iconOnly ? actionIcon(children) : children}
    </Button>
  )
  return iconOnly ? (
    <Tooltip content={label} openDelay={150}>
      <span className="ui-action-anchor">{button}</span>
    </Tooltip>
  ) : (
    button
  )
}
export function ButtonAnchor({
  className,
  children,
  href = '',
  ...props
}: import('react').AnchorHTMLAttributes<HTMLAnchorElement>) {
  return (
    <Button {...props} href={href} {...buttonAppearance(className)} size="m">
      {children}
    </Button>
  )
}

export function ButtonLabel({
  className,
  children,
  ...props
}: import('react').LabelHTMLAttributes<HTMLLabelElement>) {
  return (
    <Button
      component="label"
      {...props}
      {...buttonAppearance(className)}
      size="m"
      role="button"
      tabIndex={0}
      onKeyDown={(event) => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault()
          event.currentTarget.querySelector<HTMLInputElement>('input[type="file"]')?.click()
        }
      }}
    >
      {children}
    </Button>
  )
}

type InputProps = InputHTMLAttributes<HTMLInputElement> & { ref?: Ref<HTMLInputElement> }
export function ControlInput({
  ref,
  className,
  type = 'text',
  children,
  value,
  defaultValue,
  onChange,
  onFocus,
  onBlur,
  onKeyDown,
  onKeyUp,
  id,
  name,
  disabled,
  placeholder,
  readOnly,
  autoFocus,
  autoComplete,
  ...props
}: InputProps) {
  if (type === 'hidden' || type === 'file')
    return (
      <input
        {...props}
        ref={ref}
        className={className}
        type={type}
        id={id}
        name={name}
        disabled={disabled}
        onChange={onChange}
      />
    )
  if (type === 'checkbox' || type === 'radio') {
    const Component = type === 'checkbox' ? Checkbox : Radio
    return (
      <Component
        controlRef={ref}
        className={'ui-check ' + (className ?? '')}
        id={id}
        name={name}
        disabled={disabled}
        value={value == null ? 'on' : String(value)}
        onChange={onChange}
        onFocus={onFocus}
        onBlur={onBlur}
        checked={props.checked}
        defaultChecked={props.defaultChecked}
        controlProps={{ ...props, autoFocus }}
      >
        {children}
      </Component>
    )
  }
  return (
    <TextInput
      className={'ui-input ' + (className ?? '')}
      validationState={
        props['aria-invalid'] === true || props['aria-invalid'] === 'true' ? 'invalid' : undefined
      }
      controlRef={ref}
      id={id}
      name={name}
      disabled={disabled}
      placeholder={placeholder}
      readOnly={readOnly}
      autoFocus={autoFocus}
      autoComplete={autoComplete}
      value={value === undefined ? undefined : String(value)}
      defaultValue={defaultValue === undefined ? undefined : String(defaultValue)}
      onChange={onChange}
      onFocus={onFocus}
      onBlur={onBlur}
      onKeyDown={onKeyDown}
      onKeyUp={onKeyUp}
      type={type as 'text'}
      controlProps={{ ...props, type }}
      size="m"
    />
  )
}
export function ControlTextarea({
  ref,
  className,
  value,
  defaultValue,
  onChange,
  onFocus,
  onBlur,
  onKeyDown,
  onKeyUp,
  id,
  name,
  disabled,
  placeholder,
  readOnly,
  autoFocus,
  autoComplete,
  rows,
  ...props
}: TextareaHTMLAttributes<HTMLTextAreaElement> & { ref?: Ref<HTMLTextAreaElement> }) {
  return (
    <TextArea
      controlRef={ref}
      className={'ui-textarea ' + (className ?? '')}
      validationState={
        props['aria-invalid'] === true || props['aria-invalid'] === 'true' ? 'invalid' : undefined
      }
      id={id}
      name={name}
      disabled={disabled}
      placeholder={placeholder}
      readOnly={readOnly}
      autoFocus={autoFocus}
      autoComplete={autoComplete}
      value={value === undefined ? undefined : String(value)}
      defaultValue={defaultValue === undefined ? undefined : String(defaultValue)}
      onChange={onChange}
      onFocus={onFocus}
      onBlur={onBlur}
      onKeyDown={onKeyDown}
      onKeyUp={onKeyUp}
      rows={rows ?? 4}
      controlProps={props}
      size="m"
    />
  )
}

function selectOptions(children: ReactNode): SelectOptionProps[] {
  return Children.toArray(children).flatMap((child) => {
    if (!isValidElement(child)) return []
    const element = child as ReactElement<{
      value?: string | number
      children?: ReactNode
      disabled?: boolean
    }>
    if (element.type === 'option')
      return [
        {
          value: String(element.props.value ?? element.props.children ?? ''),
          content: element.props.children,
          disabled: element.props.disabled,
        },
      ]
    if (element.type === Fragment || element.type === 'optgroup')
      return selectOptions(element.props.children)
    return []
  })
}

/** A native form bridge retains browser constraints and existing FormData semantics.
 * The visible interactive control is Gravity Select; the bridge is never a second UI. */
export function ControlSelect({
  children,
  value,
  defaultValue,
  onChange,
  className,
  id,
  onInvalid,
  ...props
}: SelectHTMLAttributes<HTMLSelectElement>) {
  const native = useRef<HTMLSelectElement>(null),
    host = useRef<HTMLSpanElement>(null),
    generatedId = useId()
  const options = selectOptions(children)
  const [uncontrolled, setUncontrolled] = useState(String(defaultValue ?? options[0]?.value ?? ''))
  const chosen = value === undefined ? uncontrolled : String(value)
  useEffect(() => {
    const form = native.current?.form
    const reset = () => setUncontrolled(String(defaultValue ?? options[0]?.value ?? ''))
    form?.addEventListener('reset', reset)
    return () => form?.removeEventListener('reset', reset)
  }, [defaultValue, options[0]?.value])
  return (
    <span className={'ui-select ' + (className ?? '')} ref={host}>
      <Select
        id={id ?? generatedId}
        value={[chosen]}
        options={options}
        filterable={options.length > 8}
        disabled={props.disabled}
        width="max"
        size="m"
        aria-label={props['aria-label']}
        aria-labelledby={props['aria-labelledby']}
        aria-describedby={props['aria-describedby']}
        title={props.title}
        onUpdate={(values) => {
          const next = values[0] ?? ''
          if (value === undefined) setUncontrolled(next)
          const control = native.current
          if (!control) return
          control.value = next
          const event = new Event('change', { bubbles: true })
          control.dispatchEvent(event)
          onChange?.({
            ...event,
            target: control,
            currentTarget: control,
            nativeEvent: event,
            preventDefault: () => event.preventDefault(),
            stopPropagation: () => event.stopPropagation(),
            isDefaultPrevented: () => event.defaultPrevented,
            isPropagationStopped: () => false,
            persist: () => {},
          } as ChangeEvent<HTMLSelectElement>)
        }}
      />
      <select
        {...props}
        ref={native}
        tabIndex={-1}
        aria-hidden="true"
        className="ui-select-bridge"
        onFocus={() =>
          host.current?.querySelector<HTMLButtonElement>('[role="combobox"],button')?.focus()
        }
        value={chosen}
        onChange={() => {}}
        onInvalid={(event) => {
          event.preventDefault()
          onInvalid?.(event)
          host.current?.querySelector<HTMLButtonElement>('[role="combobox"],button')?.focus()
        }}
      >
        {children}
      </select>
    </span>
  )
}
