// Renders a start-end time pair as one LTR run inside the RTL page -- without this, the
// browser's bidi algorithm can reorder the two numbers around the dash (e.g. "15:00-16:45"
// rendering as "16:45-15:00").
import { formatTime } from './labels'

interface TimeRangeProps {
  start: number
  end: number
}

function TimeRange({ start, end }: TimeRangeProps) {
  return (
    <span dir="ltr">
      {formatTime(start)}–{formatTime(end)}
    </span>
  )
}

export default TimeRange
