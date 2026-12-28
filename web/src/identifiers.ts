export function shortId(value: string, peers: string[] = []) {
  const match = /^([a-z]+_)([0-9A-HJKMNP-TV-Z]{26})$/u.exec(value)
  if (!match?.[1]) return value
  const prefix = match[1]
  let length = 6
  while (length < 26 && peers.some(other => other !== value && other.startsWith(prefix)
    && other.endsWith(value.slice(-length)))) length++
  return length === 26 ? value : prefix + '…' + value.slice(-length)
}

export function personalId(owner: string) {
  return /^[0-7][0-9A-HJKMNP-TV-Z]{25}$/u.test(owner)
}
