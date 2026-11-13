// Shows a student's name, with their stable ID always reachable as a tooltip but never in
// the main text -- except on the Review screen (SPEC design pass: the instructor needs the
// ID there to tell two same-named students' lessons apart), which passes showId.
interface StudentNameProps {
  id: string
  names: Record<string, string>
  showId?: boolean
}

function StudentName({ id, names, showId = false }: StudentNameProps) {
  const name = names[id]
  if (!name) return <>{id}</>
  return (
    <span title={`מזהה: ${id}`}>
      {name}
      {showId && <> <small>(מזהה: {id})</small></>}
    </span>
  )
}

export default StudentName
