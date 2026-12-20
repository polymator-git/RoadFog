import { useId, type ReactNode } from 'react'
import './fields.css'

interface ChoiceProps<T extends string | number> {
  legend: string
  hideLegend?: boolean
  options: { value: T; label: string; icon?: ReactNode }[]
  value: T
  onChange: (value: T) => void
}

/** A segmented radio group. */
export function Choice<T extends string | number>({ legend, hideLegend, options, value, onChange }: ChoiceProps<T>) {
  const name = useId()
  return (
    <fieldset className="choice">
      <legend className={hideLegend ? 'sr-only' : undefined}>{legend}</legend>
      <div className="choice-row">
        {options.map((option) => (
          <label key={option.value}>
            <input type="radio" name={name} checked={option.value === value} onChange={() => onChange(option.value)} />
            <span>
              {option.icon}
              {option.label}
            </span>
          </label>
        ))}
      </div>
    </fieldset>
  )
}
