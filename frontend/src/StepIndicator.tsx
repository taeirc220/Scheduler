import { CheckIcon } from './Icon'
import { STEP_NAMES, type StepIndex } from './steps'

// Shown on every screen so the instructor always sees where he is and can go back to an
// earlier, already-passed step. Going forward past the current step is never offered.

interface StepIndicatorProps {
  current: StepIndex
  onNavigate: (step: StepIndex) => void
}

function StepIndicator({ current, onNavigate }: StepIndicatorProps) {
  return (
    <nav aria-label="שלבי התהליך" style={{
      padding: '16px 24px', background: 'var(--color-surface)',
      borderBottom: '1px solid var(--color-border)',
    }}>
      <ol style={{
        display: 'flex', alignItems: 'flex-start', gap: 0, listStyle: 'none',
        margin: 0, padding: 0,
      }}>
        {STEP_NAMES.map((name, index) => {
          const done = index < current
          const isCurrent = index === current
          const disabled = !done && !isCurrent
          return (
            <li
              key={name}
              style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', flex: 1, position: 'relative' }}
            >
              {index > 0 && (
                <span style={{
                  position: 'absolute', top: 15, right: '50%', width: '100%', height: 2,
                  background: index <= current ? 'var(--color-primary)' : 'var(--color-border)',
                  zIndex: 0,
                }} />
              )}
              <button
                type="button"
                disabled={disabled}
                aria-current={isCurrent ? 'step' : undefined}
                title={done ? `חזרה ל${name}` : isCurrent ? `שלב נוכחי: ${name}` : `${name} (עדיין לא זמין)`}
                onClick={() => done && onNavigate(index as StepIndex)}
                style={{
                  background: 'none', border: 'none', padding: 0,
                  cursor: done ? 'pointer' : 'default',
                  display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 6,
                  fontFamily: 'inherit', position: 'relative', zIndex: 1,
                }}
              >
                <span style={{
                  width: 32, height: 32, borderRadius: '50%',
                  display: 'flex', alignItems: 'center', justifyContent: 'center',
                  fontWeight: 700, fontSize: 14,
                  border: `2px solid ${done || isCurrent ? 'var(--color-primary)' : 'var(--color-border)'}`,
                  background: isCurrent ? 'var(--color-primary)' : done ? 'var(--color-primary-tint)' : 'var(--color-surface)',
                  color: isCurrent ? '#fff' : done ? 'var(--color-primary)' : 'var(--color-text-muted)',
                  boxShadow: isCurrent ? '0 0 0 4px var(--color-primary-tint)' : 'none',
                }}>
                  {done ? <CheckIcon size={16} /> : index + 1}
                </span>
                <span style={{
                  fontSize: 13, fontWeight: isCurrent ? 700 : 500,
                  color: isCurrent ? 'var(--color-text)' : 'var(--color-text-muted)',
                }}>
                  {name}
                </span>
              </button>
            </li>
          )
        })}
      </ol>
    </nav>
  )
}

export default StepIndicator
