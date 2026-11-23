/** A thin progress bar for a long-running background job (solve, re-solve, 50/50 comparison)
 * whose true completion time isn't known in advance -- `ceilingSeconds` is just the wall-clock
 * cap the job will be stopped at, so the bar approaches full width but rarely reaches it. */
function ProgressBar(
  { elapsedSeconds, ceilingSeconds }: { elapsedSeconds: number | null; ceilingSeconds: number },
) {
  const fraction = elapsedSeconds === null ? 0 : Math.min(1, elapsedSeconds / ceilingSeconds)
  return (
    <div
      style={{
        height: 8, borderRadius: 4, background: 'var(--color-border)', overflow: 'hidden',
      }}
    >
      <div
        style={{
          height: '100%', width: `${Math.max(4, fraction * 100)}%`,
          background: 'var(--color-primary)', transition: 'width 0.5s ease',
        }}
      />
    </div>
  )
}

export default ProgressBar
