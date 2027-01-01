const timeFormat: Intl.DateTimeFormatOptions = {
  year: 'numeric',
  month: 'short',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  hourCycle: 'h23',
  timeZoneName: 'shortOffset',
}
const localTime = new Intl.DateTimeFormat('en-GB', timeFormat)
const localTimeWithEra = new Intl.DateTimeFormat('en-GB', { ...timeFormat, era: 'short' })
const clock = new Intl.DateTimeFormat('en-GB', { hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' })

function instant(timestamp: string) {
  return new Date(timestamp.slice(0, 23) + 'Z')
}

export function HistoryTime({ timestamp, compact }: { timestamp: string; compact?: boolean }) {
  const time = instant(timestamp)
  const formatter = time.getFullYear() < 1 ? localTimeWithEra : localTime
  const full = formatter.format(time)
  return compact ? <time dateTime={timestamp} title={full}>
    <span aria-hidden="true">{clock.format(time)}</span><span className="visually-hidden">{full}</span>
  </time> : <time dateTime={timestamp}>{full}</time>
}
