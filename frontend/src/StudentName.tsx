// Shows a student's name with their stable ID available in small print and as a tooltip --
// never the ID alone (display only; logs and saved files stay ID-only, CLAUDE.md).
interface StudentNameProps {
  id: string
  names: Record<string, string>
}

function StudentName({ id, names }: StudentNameProps) {
  const name = names[id]
  if (!name) return <>{id}</>
  return (
    <span title={`מזהה: ${id}`}>
      {name} <small>(מזהה: {id})</small>
    </span>
  )
}

export default StudentName
